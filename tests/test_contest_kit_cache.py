import hashlib
import io
import os
import zipfile
from unittest.mock import patch

import pytest

from app.api.platform_routes import skills_contest_kit_zip
from app.errors import ApiError
from app.platform import skill_engine as kit


def test_kit_preserves_path_order_filters_and_hashes(tmp_path, monkeypatch):
    root = tmp_path / "kit"
    monkeypatch.setattr(kit, "CONTEST_KIT_DIR", root)
    files = {"data/example": b"one", "data.txt": b"two", "scripts/test.py": b"three"}
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for name in [".env", ".meta/doc", "data/__pycache__/ignored", "a.PYC", "b.pyo"]:
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"ignored")
    (root / "alias").symlink_to(root / "data.txt")
    (root / "outside").symlink_to(tmp_path, target_is_directory=True)

    digest = hashlib.sha256()
    for name, data in files.items():
        digest.update(name.encode() + b"\0" + data + b"\0")
    assert kit.list_contest_kit_files() == list(files)
    assert kit.compute_contest_kit_content_sha256(root) == (
        digest.hexdigest(),
        list(files),
    )
    with patch.object(kit, "_contest_kit_files", wraps=kit._contest_kit_files) as scan:
        response = skills_contest_kit_zip(principal=None)
    assert scan.call_count == 1
    assert response.headers["X-Skill-Sha256"] == digest.hexdigest()
    assert (
        response.headers["X-Skill-Zip-Sha256"]
        == hashlib.sha256(response.body).hexdigest()
    )
    with zipfile.ZipFile(io.BytesIO(response.body)) as z:
        assert z.namelist() == [f"{kit.CONTEST_KIT_NAME}/{name}" for name in files]
        for name, content in files.items():
            key = f"{kit.CONTEST_KIT_NAME}/{name}"
            assert z.read(key) == content
            mode = 0o755 if name.startswith("scripts/") else 0o644
            assert z.getinfo(key).external_attr >> 16 == mode


def test_cached_kit_checks_for_replacements_and_directory_changes(
    tmp_path, monkeypatch
):
    root = tmp_path / "kit"
    monkeypatch.setattr(kit, "CONTEST_KIT_DIR", root)
    file = root / "scripts" / "example.py"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"first")
    before = kit.get_contest_kit_manifest()
    before["files"].clear()
    with patch.object(kit, "_read_contest_kit_file", side_effect=AssertionError):
        cached = kit.evaluate_contest_kit_status(client_sha256=before["sha256"])
    assert cached["action"] == "UP_TO_DATE"
    assert cached["files"] == ["scripts/example.py"]

    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"other")
    original_mtime = file.stat().st_mtime_ns
    os.utime(replacement, ns=(original_mtime, original_mtime))
    replacement.replace(file)
    assert (
        kit.evaluate_contest_kit_status(client_sha256=before["sha256"])["action"]
        == "UPGRADE_REQUIRED"
    )
    file.rename(file.with_name("new.py"))
    assert kit.get_contest_kit_manifest()["files"] == ["scripts/new.py"]
    file.with_name("new.py").unlink()
    assert kit.compute_contest_kit_content_sha256() == ("", [])
    with pytest.raises(ApiError, match="主战竞赛技能包") as exc:
        kit.build_contest_kit_zip()
    assert exc.value.code == "CONTEST_KIT_NOT_FOUND"
