#!/usr/bin/env python3
"""Local CANNJudge client and the shared, deterministic Hub preflight. Python >=3.10."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

LIMIT = 700_000  # actual UTF-8 JSON sent to CANNJudge, strictly smaller than 700 KB
JUDGE = "https://cannjudge.cn"
TRACKS = ("main", "probe")
KINDS = ("first", "retest", "retry", "restore")
BIND = ("127.0.0.1", 17861)
BATCH_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
OP_SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")
LEGACY_SCOPE = {"batch_id": "b1", "evaluation_round_id": 1, "problem_version_id": 1}


class Rejected(ValueError):
    """Safe to show to the browser. Do not include remote content or local paths."""

    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(message)


def encode(obj):
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(files):
    return hashlib.sha256(encode(dict(sorted(files.items())))).hexdigest()


# Same normalization and k=7/window=4 Winnowing as the original isolation gate.
_CPP_KEYWORDS: frozenset[str] = frozenset(
    {
        "alignas",
        "auto",
        "bool",
        "break",
        "case",
        "char",
        "class",
        "const",
        "constexpr",
        "continue",
        "default",
        "do",
        "double",
        "else",
        "enum",
        "explicit",
        "extern",
        "false",
        "float",
        "for",
        "goto",
        "if",
        "inline",
        "int",
        "int8_t",
        "int16_t",
        "int32_t",
        "int64_t",
        "long",
        "namespace",
        "nullptr",
        "operator",
        "private",
        "protected",
        "public",
        "return",
        "short",
        "signed",
        "sizeof",
        "static",
        "struct",
        "switch",
        "template",
        "this",
        "true",
        "typedef",
        "typename",
        "uint8_t",
        "uint16_t",
        "uint32_t",
        "uint64_t",
        "unsigned",
        "using",
        "void",
        "volatile",
        "while",
    }
)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_STR_LITERAL_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_TOKEN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*|0[xX][0-9A-Fa-f]+|\d+(?:\.\d+)?|==|!=|<=|>=|<<|>>|&&|\|\||->|::|[^\s]"
)


def normalize_code_tokens(text: str) -> list[str]:
    """Strip comments, normalize strings and non-keyword identifiers for Winnowing."""
    if not text:
        return []
    stripped = _BLOCK_COMMENT_RE.sub(" ", text)
    stripped = _LINE_COMMENT_RE.sub(" ", stripped)
    stripped = _STR_LITERAL_RE.sub(" STR ", stripped)
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(stripped):
        if tok[0].isalpha() or tok[0] == "_":
            if tok == "STR":
                tokens.append("S")
            elif tok in _CPP_KEYWORDS:
                tokens.append(tok)
            else:
                tokens.append("ID")
        elif tok[0].isdigit():
            tokens.append("N")
        else:
            tokens.append(tok)
    return tokens


def winnow_fingerprints(tokens: list[str], *, k: int = 7, window: int = 4) -> set[int]:
    """Compute Winnowing k-gram fingerprints over normalized tokens."""
    n = len(tokens)
    if n < k:
        return set()
    hashes: list[int] = []
    for i in range(n - k + 1):
        gram = "\x1f".join(tokens[i : i + k]).encode("utf-8")
        digest = hashlib.blake2b(gram, digest_size=8).digest()
        hashes.append(int.from_bytes(digest, "big"))
    if len(hashes) <= window:
        return set(hashes)
    fps: set[int] = set()
    for i in range(len(hashes) - window + 1):
        fps.add(min(hashes[i : i + window]))
    return fps


DEBUG = re.compile(
    r"\b(?:\w*DEBUG\w*|\w*XRAY_?SPIN\w*|XRAY_PROBE\w*|printf|fprintf|DumpTensor|PrintTensor)\b"
    r"|(?:#\s*define\s+|-D\s*)(?:FOCUS_MODE|BENCH_SKIP_\w+|SKIP_(?:MTE\d*|VEC|SCALAR|COMPUTE|STORE|FLUSH)\w*)\b",
    re.I,
)
ID = re.compile(r"[A-Za-z0-9_-]{1,160}")
SECRET = re.compile(
    r"cannjudge_auth\s*=|\bapx_[a-z0-9_-]{36,}"
    r'|"(?:cannjudge_auth|(?:auth_|raw_|session_|set[-_])?cookies?|auth_storage|authorization|'
    r'password|passwd|secret|(?:api_|access_)?token|api_key)"\s*:',
    re.I,
)


def validate_material(data):
    """The outbox, Hub and evidence exports must never contain a local session."""
    try:
        serialized = encode(data).decode()
    except (ValueError, TypeError, RecursionError):
        raise Rejected("INVALID_MATERIAL", "材料必须是有限、可序列化的 JSON") from None
    if r"\u0000" in serialized or SECRET.search(serialized):
        raise Rejected("INVALID_MATERIAL", "材料包含无效字符或凭据，请先脱敏")


def validate_template(template):
    if not isinstance(template, list) or not 1 <= len(template) <= 512:
        raise Rejected("INVALID_TEMPLATE", "缺少可信模板")
    names = set()
    editable = set()
    for item in template:
        path = item.get("path") if isinstance(item, dict) else None
        if (
            not isinstance(path, str)
            or len(path) > 512
            or re.search(r"[\\:\x00-\x1f]", path)
            or any(p in ("", ".", "..") for p in path.split("/"))
            or path.casefold() in names
            or not isinstance(item.get("editable"), bool)
            or not isinstance(item.get("content"), str)
        ):
            raise Rejected("INVALID_TEMPLATE", "模板含无效或歧义路径")
        names.add(path.casefold())
        if item["editable"]:
            editable.add(path)
    if not editable:
        raise Rejected("INVALID_TEMPLATE", "模板不含可编辑文件")
    return editable


def fingerprints(files, editable):
    marks = set()
    for path in editable:
        marks.update(winnow_fingerprints(normalize_code_tokens(files[path]), k=7))
    if not marks:
        raise Rejected("NO_FINGERPRINTS", "可编辑代码不足以完成查重")
    return marks


def check_similarity(marks, references, *, cross_track=False):
    if not marks or not references:
        raise Rejected("NO_FINGERPRINTS", "缺少查重依据")
    for ref in references:
        # Either direction at 35% would block a later restore of the other
        # track. Public reference comparisons retain their original denominator.
        denominator = min(len(marks), len(ref)) if cross_track else len(marks)
        if len(marks.intersection(ref)) * 100 >= 35 * denominator:
            raise Rejected("SIMILARITY_BLOCKED", "跨轨或公开参考相似度达到 35%")


def shell_lines(files):
    """Compare effective shell lines independent of whitespace, without sharing source."""
    lines = []
    # The markers include their file path. A stable order also lets us check
    # that every occurrence of a repeated line survives in the original order.
    for path, content in sorted(files.items()):
        for line in _BLOCK_COMMENT_RE.sub(" ", content).splitlines():
            line = "".join(_LINE_COMMENT_RE.sub("", line).split())
            if not line.strip("{}();,"):
                continue
            lines.append(hashlib.sha256((path + "\0" + line).encode()).hexdigest())
    return lines


def line_windows(files, editable):
    """Same-path 25-line windows survive comment changes and surrounding padding."""
    windows = set()
    for path in editable:
        lines = shell_lines({path: files[path]})
        for i in range(len(lines) - 24):
            block = "".join(lines[i : i + 25]).encode()
            windows.add(hashlib.blake2b(block, digest_size=16).hexdigest())
    return windows


def check_shell(files, editable, profile):
    current = shell_lines({path: files[path] for path in editable})
    base = profile["shell_lines"]
    remaining = iter(current)
    if (
        not base
        or len(current) - len(base) > 120
        or not all(line in remaining for line in base)
    ):
        raise Rejected(
            "SHELL_LINEAGE", "探针必须按文件原序保留完整独立壳且有效新增不超过 120 行"
        )


def cookie_ok(expiry):
    if expiry.tzinfo is None or expiry.timestamp() - time.time() <= 3600:
        raise Rejected("COOKIE_EXPIRING", "Cookie 有效期须超过 1 小时")


def preflight(*, files, profile, track, shell_sha256, expires, user_id, marks_out=None):
    """Validate the exact bytes to submit. No disk, network, or platform side effects."""
    cookie_ok(expires)
    if (
        track not in TRACKS
        or (track == "probe" and not shell_sha256)
        or shell_sha256 != (profile["shell_sha256"] if track == "probe" else None)
    ):
        raise Rejected("TRACK_MISMATCH", "主线与探针壳标识不符")
    template = profile["template"]
    editable = validate_template(template)
    if set(files) != {t["path"] for t in template}:
        raise Rejected("TEMPLATE_MISMATCH", "文件清单与模板不一致")
    uploads = []
    for item in template:
        path = item["path"]
        content = files[path]
        if not item["editable"]:
            if content.encode() != item["content"].encode():
                raise Rejected("READONLY_TEMPLATE_MODIFIED", "只读模板字节差异")
            continue
        if not content.strip() or "\x00" in content:
            raise Rejected("INVALID_SOURCE", "源码为空或含无效字符")
        if DEBUG.search(content):
            raise Rejected("DEBUG_MARKER", "存在调试语句、调试宏或 XraySpin")
        uploads.append({"path": path, "content": content})
    body = {"problemId": profile["problem_id"], "userId": user_id, "files": uploads}
    if len(encode(body)) >= LIMIT:
        raise Rejected("JSON_TOO_LARGE", "提测 JSON 必须小于 700 KB")
    marks = fingerprints(files, editable)
    check_similarity(marks, profile["references"])
    if profile.get("opposite_references"):
        check_similarity(marks, profile["opposite_references"], cross_track=True)
    windows = line_windows(files, editable)
    if windows.intersection(profile["windows"]):
        raise Rejected("SIMILARITY_BLOCKED", "同一文件连续 25 行与对照材料相同")
    if track == "probe":
        check_shell(files, editable, profile)
    if marks_out is not None:
        marks_out.update(fingerprints=sorted(marks), windows=sorted(windows))
    return body


def read_files(root, template):
    validate_template(template)
    base = root.resolve(strict=True)
    files = {}
    for item in template:
        path = item["path"]
        source = (base / path).resolve(strict=True)
        if (
            not source.is_relative_to(base)
            or not source.is_file()
            or source.stat().st_size > 4 * 1024 * 1024
        ):
            raise Rejected("INVALID_SOURCE", "拒绝越界路径或超大文件")
        # read_text silently converts CRLF to LF. The template requires byte identity.
        files[path] = source.read_bytes().decode()
    return files


def read_identity(path):
    raw = json.loads(path.read_bytes())
    uid = str(raw.get("user_id") or raw.get("uid") or "").strip()
    cookies = raw.get("cookies") or []
    auth = [c for c in cookies if c.get("name") == "cannjudge_auth" and c.get("value")]
    if not uid or len(auth) != 1:
        raise Rejected("NO_SESSION", "登录态缺失或含重复身份")
    expiry = (
        auth[0].get("expires")
        or auth[0].get("expirationDate")
        or raw.get("cookie_expires_at")
    )
    if isinstance(expiry, (int, float)):
        expires = datetime.fromtimestamp(expiry, tz=timezone.utc)
    elif isinstance(expiry, str):
        expires = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
    else:
        raise Rejected("NO_SESSION", "缺少 Cookie 效期")
    if expires.tzinfo is None:
        raise Rejected("NO_SESSION", "Cookie 效期缺少时区")
    return uid, expires, "; ".join(f"{c['name']}={c['value']}" for c in cookies)


def shell_marker(root):
    path = root / ".probe-shell-only"
    if path.is_symlink():
        raise Rejected("TRACK_MISMATCH", "探针壳标记不能为符号链接")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 128:
        raise Rejected("TRACK_MISMATCH", "无效的探针壳标记")
    marker = path.read_bytes().strip()
    if not re.fullmatch(rb"[a-f0-9]{64}", marker):
        raise Rejected("TRACK_MISMATCH", "探针壳标记须填写登记的 SHA256")
    return marker.decode()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Rejected("REDIRECT", "禁止转发鉴权信息")


def request(url, headers, data=None):
    req = Request(
        url,
        data=encode(data) if data is not None else None,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            **headers,
        },
    )
    try:
        with build_opener(NoRedirect()).open(req, timeout=15) as resp:
            return json.loads(resp.read(16 * 1024 * 1024))
    except HTTPError as err:
        code = "HTTP_ERROR"
        if not url.startswith(JUDGE + "/"):
            try:
                value = json.loads(err.read(2048)).get("code")
                if isinstance(value, str) and re.fullmatch("[A-Z_0-9]{1,60}", value):
                    code = value
            except (ValueError, AttributeError):
                pass
        raise Rejected(
            code, f"服务拒绝请求（HTTP {err.code}，{code}），请核对回执"
        ) from None


def backup(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(encode(data))
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, path)


RESULTS = {
    "Pass": "AC",
    "Accepted": "AC",
    "Wrong Answer": "WA",
    "Compile Error": "CE",
    "Runtime Error": "RE",
    "Time Limit Exceeded": "TLE",
    "Memory Limit Exceeded": "MLE",
    "Fail": "FAIL",
    "Error": "ERROR",
    "System Error": "ERROR",
}


def judge_result(status, score):
    result = RESULTS.get(status)
    return "UNSCORED" if result == "AC" and score is None else result


def valid_score(value):
    if type(value) in (float, int) and value >= 0 and math.isfinite(value):
        return float(value)
    return None


def verify_identity(data, sid, pid, user_hash, *, required):
    """Manual recovery needs independent proof of ID, account and problem."""

    def field(*keys):
        values = []
        for key in keys:
            value = data.get(key)
            if isinstance(value, dict):
                value = value.get("_id") or value.get("id")
            if value is not None:
                values.append(str(value))
        if (required and not values) or len(set(values)) > 1:
            raise Rejected(
                "RECEIPT_UNVERIFIED", "平台回执缺少唯一的提交、题目或账号标识"
            )
        return values[0] if values else None

    submission = field("submissionId", "submission_id", "_id")
    problem = field("problemId", "problem_id", "problem")
    account = field("userId", "user_id", "user")
    if (
        submission is not None
        and submission != sid
        or problem is not None
        and problem != pid
        or account is not None
        and hashlib.sha256(account.encode()).hexdigest()[:16] != user_hash
    ):
        raise Rejected("RECEIPT_MISMATCH", "平台回执与提交编号、题目或账号不符")


def competition(args):
    default = None if getattr(args, "resume", None) else 1
    return {
        "batch_id": getattr(args, "batch", None),
        "evaluation_round_id": getattr(args, "round", default),
        "problem_version_id": getattr(args, "problem_version", default),
    }


def matches_scope(expected, actual):
    return (
        isinstance(actual, dict)
        and isinstance(actual.get("batch_id"), str)
        and BATCH_ID.fullmatch(actual["batch_id"])
        and all(
            type(actual.get(key)) is int and actual[key] >= 1
            for key in ("evaluation_round_id", "problem_version_id")
        )
        and all(
            value is None or actual[key] == value for key, value in expected.items()
        )
    )


class Submitter:
    def __init__(self, args):
        self.args = args
        self.scope = competition(args)
        self.revision = None
        self.origin = os.environ.get("APEX_HUB_URL", "").rstrip("/")
        url = urlsplit(self.origin)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.path
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or url.scheme == "http"
                and url.hostname in ("localhost", "127.0.0.1")
            )
        ):
            raise Rejected("BAD_HUB_URL", "请配置 HTTPS Hub 源地址")
        self.token = os.environ.get("APEX_HUB_TOKEN")
        if not self.token:
            raise Rejected("NO_TOKEN", "请配置内部 Agent 令牌")
        self.directory = Path.home() / ".apex-submit"

    def hub(self, path, data=None, *, confirm=False):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Apex-Round": str(self.scope["evaluation_round_id"]),
        }
        if self.scope["batch_id"] is not None:
            headers["X-Apex-Batch"] = self.scope["batch_id"]
        if self.revision is not None:
            headers["X-Apex-Revision"] = str(self.revision)
        if confirm:
            dedicated = os.environ.get("APEX_JUDGE_TOKEN")
            if not dedicated or dedicated == self.token:
                raise Rejected("NO_JUDGE_TOKEN", "实提需独立提测令牌")
            headers["X-Apex-Judge-Token"] = dedicated
        return request(self.origin + "/api/v1" + path, headers, data)

    def judge(self, path, data=None):
        return request(JUDGE + "/api/" + path, {"Cookie": self.cookies}, data)

    def reference(self, op, track):
        # The first read can use the team's default. Pin every subsequent call
        # to the resolved batch, even if the default changes mid-submission.
        profile = self.hub(f"/submissions/reference/{op}?track={track}")
        if (
            not matches_scope(self.scope, profile)
            or type(profile.get("revision")) is not int
            or profile["revision"] < 1
        ):
            raise Rejected(
                "BATCH_CHANGED", "批次、评测阶段或题目版本已变化，请核对总览后重新预检"
            )
        self.scope["batch_id"] = profile["batch_id"]
        self.revision = profile["revision"]
        return profile

    def run(self, task, on_registered=None):
        args = self.args
        op = task["op_slug"]
        track = task["track"]
        if (
            track not in TRACKS
            or task["kind"] not in KINDS
            or not OP_SLUG.fullmatch(op)
        ):
            raise Rejected("INVALID_TASK", "任务参数无效")
        path = args.session or Path.home() / ".cannjudge" / (
            "session.json" if track == "main" else "probe_session.json"
        )
        uid, expiry, self.cookies = read_identity(path)
        user_hash = hashlib.sha256(uid.encode()).hexdigest()[:16]
        if args.resume:
            return self.reconcile(args.resume, user_hash)
        confirm = task.get("confirm_submit") is True
        if confirm and (
            not (task.get("note") or "").strip()
            or os.environ.get("APEX_EDGE_JUDGE_KIND") != track
        ):
            raise Rejected("APPROVAL_REQUIRED", "实提需要明确审批说明和匹配的本机通道")
        profile = self.reference(op, track)
        if task["kind"] == "restore":
            if track != "main":
                raise Rejected("TRACK_MISMATCH", "仅允许主线恢复")
            op_state = self.hub("/ledger/ops/" + op)
            golden = op_state.get("golden")
            if not golden or golden["sha256"] != task["golden_sha256"]:
                raise Rejected("GOLDEN_CHANGED", "黄金版已变化，请刷新")
            files = self.hub(f"/ledger/submissions/{golden['id']}/source")["files"]
            parent = golden["git_parent"]
            tests = {"restore_from": golden["id"]}
        else:
            if not args.project or not args.tests:
                raise Rejected("MISSING_INPUT", "请指定 --project 及 --tests 测试摘要")
            source = args.project
            files = read_files(source, profile["template"])
            tests = json.loads(args.tests.read_bytes())
            parent = (
                args.git_parent
                or subprocess.check_output(
                    ["git", "-C", str(source), "rev-parse", "HEAD"],
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                    text=True,
                ).strip()
            )
        body = {
            **task,
            "files": files,
            "tests": tests,
            "cookie_expires_at": expiry.isoformat(),
            "user_id_bytes": len(encode(uid)) - 2,
            "reference_sha256": profile["reference_sha256"],
            "git_parent": parent,
        }
        try:
            marker = None if task["kind"] == "restore" else shell_marker(args.project)
            body["shell_sha256"] = marker
            validate_material(body)
            submission = preflight(
                files=files,
                profile=profile,
                track=track,
                shell_sha256=marker,
                expires=expiry,
                user_id=uid,
            )
        except Rejected as err:
            # No code or raw Cookie in the independent local rejection trail.
            event = {
                "op_slug": op,
                "track": track,
                "code": err.code,
                "cookie_expires_at": expiry.isoformat(),
            }
            backup(
                self.directory / f"blocked-{uuid4()}.json",
                {**event, "scope": self.scope},
            )
            self.hub("/submissions/blocked", event)
            raise
        if not confirm:
            return self.hub("/submissions/check", body)
        # Compare with the live Judge template before reserving capacity.
        pid = profile["problem_id"]
        live = self.judge(
            f"problems/{quote(pid, safe='')}/template?userId={quote(uid, safe='')}"
        )
        template = live.get("data", live).get("files")
        validate_template(template)

        def immutable(entries):
            return {t["path"]: None if t["editable"] else t["content"] for t in entries}

        if immutable(template) != immutable(profile["template"]):
            raise Rejected("TEMPLATE_CHANGED", "平台模板已变化，请更新可信模板")
        cookie_ok(expiry)
        request_id = str(uuid4())
        record = {
            "hub": self.origin,
            "scope": self.scope,
            "account": user_hash,
            "request": request_id,
            "body": body,
            "problem_id": pid,
        }
        state_path = self.directory / (request_id + ".json")
        backup(state_path, record)
        print(
            f"本机备份 {request_id}，若断线请用 --resume {request_id} 对账。",
            file=sys.stderr,
        )
        reserved = self.hub(
            "/submissions/confirm",
            {**body, "account_fingerprint": user_hash, "request_id": request_id},
            confirm=True,
        )
        row_id = reserved["id"]
        record["id"] = row_id
        backup(state_path, record)
        print(f"已获一次授权 {row_id}", file=sys.stderr)
        receipt = self.judge("submissions/submit", submission)
        sid = (receipt.get("data") or {}).get("submissionId")
        if not isinstance(sid, str) or not ID.fullmatch(sid):
            raise Rejected("NO_RECEIPT", "平台未返回有效编号，请先核账，禁止自动重发")
        record["submission_id"] = sid
        backup(state_path, record)
        return self.reconcile(request_id, user_hash, on_registered)

    def reconcile(self, key, user_hash, on_registered=None):
        path = self.directory / (str(UUID(str(key))) + ".json")
        record = json.loads(path.read_bytes())
        original = record.get("scope", LEGACY_SCOPE)
        if (
            record["request"] != str(key)
            or not matches_scope(self.scope, original)
            or original.keys() != self.scope.keys()
            or record["hub"] != self.origin
            or record["account"] != user_hash
            or record["body"]["track"] != self.args.track
            or record["body"]["op_slug"] != self.args.op
        ):
            raise Rejected("IDENTITY_CHANGED", "账号或工作空间不匹配")
        self.scope = original.copy()
        if self.args.resume:
            status = self.hub(f"/submissions/requests/{key}")
            if record.get("id") and record["id"] != status["id"]:
                raise Rejected("RECEIPT_MISMATCH", "本地备份与 Hub 预扣流水不符")
            record["id"] = status["id"]
            if self.args.confirm_not_received:
                if record.get("submission_id") or status["submission_id"]:
                    raise Rejected("RECEIPT_EXISTS", "已有平台回执，不得撤销")
                return self.hub(
                    f"/submissions/requests/{key}/not-received",
                    {"confirmed_not_received": True, "note": self.args.note},
                )
            if status["submission_id"]:
                if (
                    record.get("submission_id")
                    and record["submission_id"] != status["submission_id"]
                ):
                    raise Rejected("RECEIPT_MISMATCH", "本地备份与 Hub 平台编号不符")
                record["submission_id"] = status["submission_id"]
        sid = record.get("submission_id") or self.args.submission_id
        if not sid or not ID.fullmatch(sid) or not record.get("id"):
            raise Rejected(
                "NO_RECEIPT", "请先人工核账，确认收单后通过 --submission-id 补齐编号"
            )
        if self.args.submission_id and sid != self.args.submission_id:
            raise Rejected("RECEIPT_MISMATCH", "补录编号与已有平台编号不符")
        pid = record["problem_id"]

        def fetch(*, required=False):
            response = self.judge("submissions/" + quote(sid, safe=""))
            data = response.get("data", response)
            if not isinstance(data, dict) or not data.get("status"):
                raise Rejected("RECEIPT_UNVERIFIED", "平台未返回有效的判题记录")
            verify_identity(data, sid, pid, user_hash, required=required)
            return data

        final = record.get("final")
        if final:
            if final["submission_id"] != sid or final["id"] != record["id"]:
                raise Rejected("RECEIPT_MISMATCH", "本地终态与本次流水不符")
            if final["result"] == "UNSCORED":
                # First settle a locally cached result whose HTTP acknowledgement
                # may have been lost, then allow only a missing score to be added.
                settled = self.hub("/submissions/report", final)
                data = fetch()
                if RESULTS.get(data["status"]) != "AC":
                    raise Rejected("RECEIPT_MISMATCH", "平台判题状态已变化，请人工复核")
                score = valid_score(data.get("score"))
                if score is None:
                    score = self.lookup_score(pid, sid)
                if score is None:
                    return settled
                final.update(result="AC", score=score)
                final["receipt"]["score"] = score
                backup(path, record)
            return self.hub("/submissions/report", final)

        # A manually entered number is not a receipt. Never bind it to the
        # reservation or to the backup before the Judge confirms all three IDs.
        data = fetch(required=True) if not record.get("submission_id") else None
        pending = {
            "id": record["id"],
            "submission_id": sid,
            "result": "PENDING",
            "receipt": {"submissionId": sid},
        }
        registered = self.hub("/submissions/report", pending)
        record["submission_id"] = sid
        backup(path, record)
        if on_registered:
            on_registered(registered)
        deadline = time.monotonic() + self.args.timeout
        while data is not None or time.monotonic() < deadline:
            data = data or fetch()
            status = data["status"]
            if status in RESULTS:
                score = valid_score(data.get("score"))
                if score is None and RESULTS[status] == "AC":
                    score = self.lookup_score(pid, sid)
                vis = [
                    case["time"]
                    for case in data.get("result") or []
                    if isinstance(case, dict)
                    and valid_score(case.get("time")) is not None
                ]
                final = {
                    **pending,
                    "result": judge_result(status, score),
                    "score": score,
                    "receipt": {
                        "submissionId": sid,
                        "status": status,
                        "score": score,
                        "vis_times": vis,
                    },
                }
                record["final"] = final
                backup(path, record)
                return self.hub("/submissions/report", final)
            data = None
            time.sleep(3)
        return registered

    def lookup_score(self, pid, sid):
        for page in range(1, 15):
            try:
                result = self.judge(
                    f"problems/{quote(pid, safe='')}/ranking?page={page}&size=100"
                )
            except (OSError, ValueError):
                # The ranking is optional. Its outage must not pin a finished
                # submission in PENDING or prevent a manual golden restore.
                break
            rows = result.get("rows") if isinstance(result, dict) else None
            if not isinstance(rows, list) or not rows:
                break
            for item in rows:
                if not isinstance(item, dict):
                    continue
                key = item.get("submission_id")
                if not key and isinstance(item.get("submission"), dict):
                    key = item["submission"].get("_id")
                if key == sid:
                    return valid_score(item.get("score"))
            if type(result.get("pages")) is int and page >= result["pages"]:
                break
        return None


def safe_run(args, task, on_registered=None):
    try:
        return 200, Submitter(args).run(task, on_registered)
    except Rejected as exc:
        return 400, {"code": exc.code, "message": exc.message}
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        subprocess.SubprocessError,
    ):
        return 400, {
            "code": "INVALID_OR_UNAVAILABLE",
            "message": "本机配置、材料或网络不可用。若已确认提测，请先核账，禁止重发。",
        }


def local_handler(args):
    """A loopback bridge bound to exactly one configured project, lane, and Hub origin."""
    submitter = Submitter(args)
    origin = submitter.origin
    if submitter.scope["batch_id"] is None:
        args.batch = submitter.reference(args.op, args.track)["batch_id"]

    class Bridge(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def allow(self):
            if (
                self.path != "/submit"
                or self.headers.get("Host") != f"{BIND[0]}:{BIND[1]}"
                or self.headers.get("Origin") != origin
            ):
                self.send_error(403)
                return False
            return True

        def reply(self, status, data):
            body = encode(data)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header(
                "Access-Control-Allow-Headers", "Content-Type, X-Apex-Requested-With"
            )
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            if self.allow():
                self.reply(200, {})

        def do_POST(self):
            if not self.allow():
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not (
                    0 < size <= 8192
                    and self.headers.get("X-Apex-Requested-With") == "web"
                    and self.headers.get_content_type() == "application/json"
                ):
                    raise ValueError()
                task = json.loads(self.rfile.read(size))
                allowed = {
                    "op_slug",
                    "track",
                    "kind",
                    "lock_id",
                    "expected_parent_rev",
                    "golden_sha256",
                    "reservation_id",
                    "confirm_submit",
                    "note",
                }
                if not isinstance(task, dict):
                    raise ValueError()
                # Pin the bridge to the exact batch, stage and version passed by the browser.
                for key, expected in submitter.scope.items():
                    supplied = task.pop(key, LEGACY_SCOPE[key])
                    if type(expected) is not type(supplied) or supplied != expected:
                        raise ValueError()
                if (
                    set(task) - allowed
                    or task.get("track") != args.track
                    or task.get("op_slug") != args.op
                    or task.get("confirm_submit") is not True
                    or not isinstance(task.get("note"), str)
                ):
                    raise ValueError()
            except (ValueError, TypeError, RecursionError):
                self.reply(
                    400, {"code": "BAD_TASK", "message": "题目、通道或确认信息有误"}
                )
                return
            replied = False

            def on_registered(record):
                nonlocal replied
                replied = True
                try:
                    self.reply(200, record)
                    self.wfile.flush()
                    self.connection.shutdown(1)
                except OSError:
                    # Closing a browser tab must not abort settlement of a live entry.
                    pass

            status, result = safe_run(args, task, on_registered)
            if not replied:
                self.reply(status, result)
            elif status != 200:
                print(result["message"], file=sys.stderr)

    return Bridge


def main(argv=None):
    parser = argparse.ArgumentParser(description="Ascend Apex 本机提测，默认只预检")
    parser.add_argument("--op", required=True)
    parser.add_argument("--batch", help="默认使用战队当前批次，对账时沿用原单批次")
    parser.add_argument(
        "--round", type=int, help="评测阶段编号，默认 1，对账时沿用原单"
    )
    parser.add_argument(
        "--problem-version", type=int, help="题目版本，默认 1，对账时沿用原单"
    )
    parser.add_argument("--track", choices=TRACKS, required=True)
    parser.add_argument("--kind", choices=KINDS, default="first")
    parser.add_argument("--lock-id")
    parser.add_argument("--expected-parent-rev", type=int)
    parser.add_argument("--golden-sha256")
    parser.add_argument("--reservation-id")
    parser.add_argument("--project", type=Path)
    parser.add_argument("--tests", type=Path, help="本地四集测试摘要 JSON")
    parser.add_argument("--git-parent")
    parser.add_argument("--session", type=Path)
    parser.add_argument("--timeout", type=int, default=900, help="轮询判题秒数")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", action="store_true", help="本机 Web 提测桥接")
    mode.add_argument("--resume", type=UUID, help="用本地备份编号对账，绝不重发")
    mode.add_argument("--confirm-submit", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    parser.add_argument("--submission-id", help="仅对账用，补录已确认的平台回执编号")
    parser.add_argument(
        "--confirm-not-received",
        action="store_true",
        help="人工核实平台未收单后解除预扣，需 --resume 及 --note",
    )
    parser.add_argument("--note", default="")
    args = parser.parse_args(argv)
    if not OP_SLUG.fullmatch(args.op):
        parser.error("题目参数无效")
    if (
        (args.batch is not None and not BATCH_ID.fullmatch(args.batch))
        or (args.round is not None and args.round < 1)
        or (args.problem_version is not None and args.problem_version < 1)
    ):
        parser.error("批次、评测阶段或题目版本无效")
    if not args.resume:
        args.round = args.round or 1
        args.problem_version = args.problem_version or 1
    if args.submission_id and not args.resume:
        parser.error("平台提交编号仅用于 --resume 对账")
    if args.confirm_not_received and (
        not args.resume or not args.note.strip() or args.submission_id
    ):
        parser.error("确认未收单需要 --resume、--note，且不得提供平台提交编号")
    if args.serve:
        try:
            with ThreadingHTTPServer(BIND, local_handler(args)) as httpd:
                print(
                    f"本机提测服务已启动 {BIND[0]}:{BIND[1]}，批次 {args.batch}，阶段 {args.round}，题目 {args.op} v{args.problem_version}，通道 {args.track}"
                )
                httpd.serve_forever()
        except Rejected as exc:
            parser.error(exc.message)
        except (OSError, ValueError):
            parser.error("请核对 Hub 连接、可信模板和本机端口")
        return 0
    task = {
        "op_slug": args.op,
        "track": args.track,
        "kind": args.kind,
        "lock_id": args.lock_id,
        "expected_parent_rev": args.expected_parent_rev,
        "golden_sha256": args.golden_sha256,
        "reservation_id": args.reservation_id,
        "confirm_submit": args.confirm_submit,
        "note": args.note,
    }
    status, result = safe_run(args, task)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
