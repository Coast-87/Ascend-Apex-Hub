"""Download static skill bundles and the local browser integration."""

import io
import zipfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse

from app.auth import Principal, require_scope
from app.platform import material_policy as policy

router = APIRouter(prefix="/api/v1", tags=["platform"])
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]


@router.get("/tools/cookie.zip")
def download_cookie_extension(principal: Reader):
    root = Path(__file__).resolve().parents[2] / "tools" / "cannjudge-cookie-ext"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in (
            "manifest.json",
            "install_native_host.py",
            "native_host.py",
            "popup.css",
            "popup.html",
            "popup.js",
            "receiver.py",
            "README.md",
        ):
            archive.writestr(f"{root.name}/{name}", (root / name).read_bytes())
    return Response(
        out.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="cannjudge-cookie-ext.zip"'
        },
    )


@router.get("/material/public-summary")
def material_public_summary(principal: Reader):
    return JSONResponse(
        policy.published(principal), headers={"Cache-Control": "private, no-store"}
    )


@router.get("/skills/core.md")
def skills_core_markdown(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    markdown, ver, sig, key_id = skill_engine.read_core_skill()
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "X-Skill-Version": ver,
            "X-Skill-Signature": sig or "",
            "X-Skill-Key-Id": key_id or "",
        },
    )


@router.get("/skills/contest-kit.md")
def skills_contest_kit_markdown(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    markdown, ver = skill_engine.read_contest_kit_markdown()
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "X-Skill-Version": ver,
            "Cache-Control": "no-store",
        },
    )


@router.get("/skills/contest-kit/manifest")
def skills_contest_kit_manifest(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    manifest = skill_engine.get_contest_kit_manifest()
    return JSONResponse(
        content=manifest,
        headers={
            "X-Skill-Version": str(manifest.get("version") or ""),
            "X-Skill-Sha256": str(manifest.get("sha256") or ""),
            "X-Skill-Zip-Sha256": str(manifest.get("zip_sha256") or ""),
            "Cache-Control": "no-store",
        },
    )


@router.get("/skills/contest-kit.zip")
def skills_contest_kit_zip(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    payload, manifest = skill_engine.build_contest_kit_bundle()
    ver = manifest["version"]
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "X-Skill-Version": ver,
            "X-Skill-Sha256": str(manifest.get("sha256") or ""),
            "X-Skill-Zip-Sha256": str(manifest.get("zip_sha256") or ""),
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="ascendc-op-contest-kit-v{ver}.zip"',
        },
    )


@router.get("/skills/probe.md")
def skills_probe_markdown(principal: Reader):
    from app.platform import skill_engine

    markdown, version = skill_engine.read_probe_markdown()
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={"X-Skill-Version": version, "Cache-Control": "no-store"},
    )


def _probe_headers(manifest):
    return {
        "X-Skill-Version": manifest["version"],
        "Cache-Control": "no-store",
        "X-Skill-Sha256": manifest["sha256"],
        "X-Skill-Zip-Sha256": manifest["zip_sha256"],
    }


@router.get("/skills/probe/manifest")
def skills_probe_manifest(principal: Reader):
    from app.platform import skill_engine

    _, manifest = skill_engine.build_probe_bundle()
    return JSONResponse(content=manifest, headers=_probe_headers(manifest))


@router.get("/skills/probe.zip")
def skills_probe_zip(principal: Reader):
    from app.platform import skill_engine

    payload, manifest = skill_engine.build_probe_bundle()
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            **_probe_headers(manifest),
            "Content-Disposition": f'attachment; filename="{manifest["name"]}-v{manifest["version"]}.zip"',
        },
    )
