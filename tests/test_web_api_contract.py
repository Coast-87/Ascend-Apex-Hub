"""Check the shipped browser modules against FastAPI without running a database."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest
from starlette.routing import Mount, compile_path

from app.main import app

WEB = Path(__file__).resolve().parents[1] / "app" / "web"
ASSETS = WEB / "assets"
MODULES = {
    "index": sorted((ASSETS / "v3").glob("*.js")),
    "login": [ASSETS / "login.js", ASSETS / "summit-auth.js"],
    "join": [ASSETS / "join.js", ASSETS / "summit-auth.js"],
}

# The shared api.js wrappers receive a variable. Check each concrete caller instead.
CALL = re.compile(r"\b(apiFetch|send|fetch|downloadFile)\(\s*")
ARGUMENTS = re.compile(
    r"""(['"\x60])(?P<url>[^'"\x60]+)\1"""
    r"""(?:\s*,\s*(?:\{\s*method:\s*)?['"](?P<method>[A-Z]+)['"])?"""
)


def browser_requests():
    for page, modules in MODULES.items():
        html = (WEB / f"{page}.html").read_text()
        for url in re.findall(r'href="(/api/[^"]+)"', html):
            yield page, "get", url
        for module in modules:
            if module.name == "api.js":
                continue
            source = module.read_text()
            for url in re.findall(r"['\"](/api/v1/[^'\"]+\.(?:py|zip))['\"]", source):
                yield module.name, "get", url
            for call in CALL.finditer(source):
                args = ARGUMENTS.match(source, call.end())
                line = source.count("\n", 0, call.start()) + 1
                where = f"{module.name}:{line}"
                assert args, f"{where} uses an unrecognised API call"
                url = args["url"]
                if url.startswith("http://"):
                    assert url == "http://127.0.0.1:17861/submit"
                    assert args["method"] == "POST"
                    continue
                yield where, (args["method"] or "GET").lower(), url


def test_browser_requests_match_registered_routes():
    routes = [
        (compile_path(path)[0], ops) for path, ops in app.openapi()["paths"].items()
    ]
    for where, method, url in browser_requests():
        # Drop a trailing interpolated query string and keep dynamic path segments.
        path, _, query = url.partition("?")
        path = re.sub(r"(?<!/)\$\{\w+\}$", "", path)
        path = re.sub(r"\$\{[^}]+\}", "value", path)
        operation = next(
            (
                ops[method]
                for pattern, ops in routes
                if pattern.fullmatch(path) and method in ops
            ),
            None,
        )
        assert operation, f"{where} has no matching route for {method.upper()} {url}"
        declared = {
            p["name"] for p in operation.get("parameters", []) if p["in"] == "query"
        }
        unknown = set(re.findall(r"(?:^|&)(\w+)=", query)) - declared
        assert not unknown, (
            f"{where} uses unsupported query parameters {unknown} for {url}"
        )


@pytest.mark.parametrize("page", MODULES)
def test_browser_controls_have_matching_elements(page):
    html = (WEB / f"{page}.html").read_text()
    ids = Counter(re.findall(r'\bid="([^"]+)"', html))
    for target in re.findall(r'aria-(?:controls|labelledby)="([^"]+)"', html):
        assert not set(target.split()) - ids.keys()
    for asset in re.findall(r'(?:src|href)="/manage/assets/([^"?#]+)', html):
        assert (ASSETS / asset).is_file(), f"Missing {asset} on {page}"
    assert not [key for key, count in ids.items() if count > 1]
    source = "\n".join(module.read_text() for module in MODULES[page])
    used = set(re.findall(r"""(?:byId|getElementById)\(['"]([\w-]+)['"]\)""", source))
    assert not used - ids.keys()


def test_mcp_setup_url_is_mounted():
    source = (ASSETS / "v3" / "settings.js").read_text()
    endpoint = re.search(r"url:\s*\x60\$\{hub\}(/api/[^\x60]+)\x60", source)
    mounts = {route.path for route in app.routes if isinstance(route, Mount)}
    assert endpoint and endpoint[1] in mounts


def test_slim_workspace_has_exactly_five_views_and_no_retired_modules():
    html = (WEB / "index.html").read_text()
    assert re.findall(r'data-view="([a-z]+)"', html) == [
        "welcome",
        "home",
        "kb",
        "compute",
        "settings",
    ]
    for label in (
        "赛况速览",
        "写锁与待处理",
        "队长置顶公告",
        "知识与探针",
        "提测与配额",
        "设置与审计",
    ):
        assert label in html
    for asset in (
        "commander.js",
        "council.js",
        "platform.js",
        "v3/ai.js",
        "v3/probe-policy.js",
        "v3/research.js",
    ):
        assert not (ASSETS / asset).exists()
    source = "\n".join(module.read_text() for module in MODULES["index"])
    for retired in (
        "command-center",
        "council",
        "promote_main",
        "base_reanchor",
        "paired_baseline",
        "/compute/jobs",
        "/research",
        "/skills/evolve",
        "工单",
    ):
        assert retired not in source
    assert "innerHTML" not in source
    assert "eval(" not in source


def test_submission_bridge_is_limited_to_workspace_and_loopback_path():
    from fastapi.testclient import TestClient

    with TestClient(app) as browser:
        for path in ("/manage", "/join/sample", "/login"):
            response = browser.get(path)
            policy = response.headers["content-security-policy"]
            assert "script-src 'self';" in policy
            if path == "/manage":
                assert "connect-src 'self' http://127.0.0.1:17861/submit;" in policy
            else:
                assert "connect-src 'self';" in policy
                assert "127.0.0.1" not in policy
