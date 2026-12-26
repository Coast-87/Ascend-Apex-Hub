"""Offline regression for package integrity, guidance and the research handoff."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import mcp_remote
from app.errors import ApiError
from app.platform import commander, probe_guidance, skill_engine
from app.platform.command_center import council_worker, executor
from app.platform.research import handoff
from app.platform.research.schema import Handoff
from clients import apex_edge as edge


class PackageHub:
    def __init__(self):
        self.raw, self.manifest = skill_engine.build_probe_bundle()
        self.downloads = 0

    def request_json(self, method, path):
        assert (method, path) == ("GET", "/api/v1/skills/probe/manifest")
        return self.manifest

    def request_bytes(self, method, path, *, accept):
        assert (method, path, accept) == (
            "GET",
            "/api/v1/skills/probe.zip",
            "application/zip",
        )
        self.downloads += 1
        return self.raw, {}


@pytest.fixture
def package(monkeypatch):
    monkeypatch.delenv("APEX_SNAPSHOT_SIGNING_KEY", raising=False)
    return PackageHub()


def test_signed_fetch_and_cache(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "APEX_SNAPSHOT_SIGNING_KEY", base64.b64encode(key.private_bytes_raw()).decode()
    )
    pub = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    hub = PackageHub()
    assert (hub.raw, hub.manifest) == skill_engine.build_probe_bundle()
    assert hub.manifest["files"] == sorted(hub.manifest["file_sha256"])
    target = tmp_path / "probe"
    result = edge.ensure_probe_synced(hub, target, pubkey_b64=pub)
    assert result["signature_verified"] and result["status"] == "installed"
    assert (
        edge.ensure_probe_synced(hub, target, pubkey_b64=pub)["status"] == "up_to_date"
    )
    assert hub.downloads == 1
    assert (target / "SKILL.md").read_text(
        encoding="utf8"
    ) in mcp_remote.resource_probe_skill()
    assert result["version"] == skill_engine.PROBE_VERSION
    assert (
        'version: "' + result["version"] + '"' in skill_engine.read_probe_markdown()[0]
    )
    assert "probe_templates.md" not in repr(hub.manifest)
    hub.manifest["version"] = "8.0.0"
    with pytest.raises(edge.EdgeError):
        edge.ensure_probe_synced(hub, target, pubkey_b64=pub)
    assert hub.downloads == 1


def test_zip_install_and_offline_handoff(tmp_path, package):
    target = tmp_path / "bundle"
    edge.ensure_probe_synced(package, target)

    def run(*args):
        return subprocess.run(
            [sys.executable, "-B", *args], cwd=target, capture_output=True, check=True
        ).stdout

    data = json.loads(run("scripts/handoff.py", "references/example"))
    batch = handoff.convert(Handoff.model_validate(data))
    assert batch.dry_run
    assert [(e.attribute, e.verdict) for e in batch.entries if e.kind == "claim"] == [
        ("rank", "confirmed"),
        ("dtype", "unknown"),
    ]
    run("-m", "unittest", "discover", "-s", "tests")
    assert edge.ensure_probe_synced(package, target)["status"] == "up_to_date"
    assert edge.ensure_probe_synced(package, target, force=True)["status"] == "updated"
    (target / "notes.md").write_bytes(b"local")
    with pytest.raises(edge.EdgeError, match="Local changes"):
        edge.ensure_probe_synced(package, target, force=True)
    assert (target / "notes.md").read_bytes() == b"local"


@pytest.mark.parametrize(
    "kind",
    [
        "zip",
        "digest",
        "member",
        "protocol",
        "python",
        "path",
        "unknown",
        "signature",
        "duplicate",
        "symlink",
    ],
)
def test_rejected_update_preserves_previous(kind, tmp_path, package):
    target = tmp_path / "bundle"
    edge.ensure_probe_synced(package, target)
    before = {
        p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()
    }
    m = package.manifest
    if kind == "zip":
        package.raw += b"bad"
    elif kind == "digest":
        m["sha256"] = "0" * 64
    elif kind == "member":
        m["file_sha256"]["SKILL.md"] = "0" * 64
    elif kind == "protocol":
        m["min_protocol"] = 99
    elif kind == "python":
        m["min_python"] = "99.0"
    elif kind == "unknown":
        m["required_capabilities"].append("future-v3")
    elif kind in {"path", "duplicate", "symlink"}:
        stream = io.BytesIO(package.raw)
        with zipfile.ZipFile(stream, "a") as z:
            if kind == "path":
                z.writestr("../untracked", "bad")
            elif kind == "duplicate":
                with pytest.warns(UserWarning):
                    z.writestr(z.namelist()[0], "bad")
            else:
                z.infolist()[0].external_attr = 0o120777 << 16
                z.comment = b"changed"
        package.raw = stream.getvalue()
        m["zip_sha256"] = hashlib.sha256(package.raw).hexdigest()
    with pytest.raises(edge.EdgeError):
        edge.ensure_probe_synced(
            package,
            target,
            force=True,
            pubkey_b64="required" if kind == "signature" else "",
        )
    assert before == {
        p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()
    }


def test_switch_failure_restores_old_directory(tmp_path, package, monkeypatch):
    target = tmp_path / "bundle"
    edge.ensure_probe_synced(package, target)
    original = os.replace

    def fail_once(src, dest):
        if Path(src).name == "new" and dest == target:
            raise OSError("simulated switch failure")
        return original(src, dest)

    monkeypatch.setattr(os, "replace", fail_once)
    with pytest.raises(OSError, match="switch failure"):
        edge.ensure_probe_synced(package, target, force=True)
    assert edge.ensure_probe_synced(package, target)["status"] == "up_to_date"


def test_role_prompts_and_custom_preservation():
    for preset in commander.BUILTIN_PROMPT_TEMPLATES:
        data = preset["content_json"]
        profile = SimpleNamespace(system_prompt="", role_kind=data["role_kind"])
        assert (
            probe_guidance.effective_prompt(profile, commander.BUILTIN_PROMPT_TEMPLATES)
            == data["system_prompt"]
        )
        assert data["system_prompt"].count(probe_guidance.GUIDANCE) == 1
    profile = SimpleNamespace(
        system_prompt="my own instructions",
        role_kind="probe_analyst",
        context_config_json={},
        model_name="fake",
    )
    msg = SimpleNamespace(content="review", intent="chat", response_json={})
    body, _ = executor._build_prompt(
        profile=profile,
        message=msg,
        focus_op_slug="example",
        context={},
        history=[{"content": "探针不设次数上限"}],
    )
    prompt = body["messages"][0]["content"]
    assert (
        prompt.startswith(profile.system_prompt) and probe_guidance.GUIDANCE in prompt
    )
    assert "探针不设次数上限" not in prompt and "历史指令" in prompt
    assert "探针不设次数上限" in body["messages"][1]["content"]
    assert profile.system_prompt == "my own instructions"
    messages = council_worker.consultation_messages(
        "probe_analyst", {}, {}, {}, "review", []
    )
    assert probe_guidance.GUIDANCE in messages[0]["content"]
    profile.system_prompt = "custom 探针不设次数上限"
    with pytest.raises(ApiError):
        probe_guidance.effective_prompt(profile, commander.BUILTIN_PROMPT_TEMPLATES)


def test_conflicting_canary_or_rollback_rejected():
    bad = {"rule_id": "r", "rule_text": "探针不设次数上限", "state": "CANARY"}
    with pytest.raises(ApiError):
        skill_engine.render_overlay_markdown([bad], [], 1, "CANARY")
    release = SimpleNamespace(overlay_rules_json=[bad], rendered_md="")
    with pytest.raises(ApiError):
        skill_engine.rollback_skill_release(
            SimpleNamespace(scalar=lambda _: release), None, 1
        )
    assert "HARD_BAN" in skill_engine.render_overlay_markdown(
        [dict(bad, rule_text="HARD_BAN")], [], 1, "CANARY"
    )


def test_core_handshake_preserves_existing_clients():
    assert skill_engine.check_skill_version("1.0.0") == "OK"
    assert skill_engine.check_skill_version("1.1.0") == "OK"
    assert (
        skill_engine.check_skill_version("1.0.0", "1.1.0") == "SKILL_UPGRADE_REQUIRED"
    )
    assert skill_engine.check_skill_version("0.9.0") == "SKILL_UPGRADE_REQUIRED"
    assert skill_engine.check_skill_version("1.0.1") == "OVERLAY_SYNCED"


def test_ledger_decisions_and_replayed_submission(tmp_path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/ascendc-op-contest-kit/scripts/score_and_ledger.py"
    )
    ledger = tmp_path / "ledger.json"

    def run(cmd, *args):
        subprocess.run(
            [sys.executable, "-B", str(script), cmd, "--ledger", str(ledger), *args],
            check=True,
            capture_output=True,
        )
        return json.loads(ledger.read_text(encoding="utf-8"))

    run("init", "--op", "synthetic", "--baseline-vis-mean", "80")
    args = (
        "--tag",
        "A",
        "--hypothesis",
        "layout",
        "--decision",
        "keep",
        "--platform-score",
        "75",
        "--vis-mean",
        "80",
    )
    first = run("record", *args)
    replay = run("record", *args)
    observed = run("record", *args, "--is-probe")
    assert [entry["kind"] for entry in observed["entries"]] == ["eval", "eval", "probe"]
    assert [entry["norm_score"] for entry in observed["entries"]] == [75.0] * 3
    assert first["best_tag"] == replay["best_tag"] == "A"
    assert first["consecutive_no_gain"] == 0
    assert replay["consecutive_no_gain"] == observed["consecutive_no_gain"] == 1
    assert observed["probe_count"] == 1


def test_local_edit_during_download_is_preserved(tmp_path, package, monkeypatch):
    target = tmp_path / "probe"
    edge.ensure_probe_synced(package, target)
    fetch = package.request_bytes

    def edited(*args, **kwargs):
        (target / "local.txt").write_text("keep", encoding="utf-8")
        return fetch(*args, **kwargs)

    monkeypatch.setattr(package, "request_bytes", edited)
    with pytest.raises(edge.EdgeError, match="Local changes"):
        edge.ensure_probe_synced(package, target, force=True)
    assert (target / "local.txt").read_text(encoding="utf-8") == "keep"
    assert (target / "SKILL.md").exists()


def test_published_probe_metadata_and_archive_agree(package):
    manifest = package.manifest
    markdown, version = skill_engine.read_probe_markdown()
    assert version == manifest["version"]
    assert f'version: "{version}"' in markdown.split("---")[1]
    assert manifest["file_count"] == 23
    assert (
        manifest["companion_min_versions"]["ascend-apex-thin"]
        == skill_engine.CORE_SKILL_VERSION
    )
    assert (
        manifest["companion_min_versions"]["ascendc-op-contest-kit"]
        == skill_engine.CONTEST_KIT_VERSION
    )
