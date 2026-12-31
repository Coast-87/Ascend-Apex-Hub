import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from material_fixtures import enroll
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.admin import create_private_space, issue_token
from app.auth import SCOPES
from app.main import app


@pytest.fixture
def platform_hub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    admin_url = os.getenv("APEX_TEST_DB_URL")
    api_url = os.getenv("APEX_TEST_API_DB_URL")
    if not admin_url or not api_url:
        pytest.skip(
            "Configure APEX_TEST_DB_URL and APEX_TEST_API_DB_URL for PostgreSQL 17 RLS tests"
        )
    monkeypatch.setenv("APEX_DATABASE_URL", api_url)
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(tmp_path / "policy.json"))

    administrator = create_engine(admin_url)
    identities: list[tuple[UUID, UUID, dict[str, str], str]] = []
    with Session(administrator) as database, database.begin():
        for label in ("team-a", "team-b"):
            slug = f"{label}-{uuid4().hex[:8]}"
            space_id, team_id = create_private_space(
                database, f"space-{slug}", f"team-{slug}"
            )
            agent_id, token = issue_token(
                database, space_id, team_id, list(SCOPES), label=f"captain-{label}"
            )
            enroll(space_id, agent_id)
            identities.append(
                (space_id, team_id, {"Authorization": f"Bearer {token}"}, token)
            )

    with TestClient(app) as client:
        yield client, administrator, identities
    administrator.dispose()
