"""Optional loopback browser test. Invoked by integration.sh on its disposable DB."""

import json
import os
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import uvicorn
from material_fixtures import enroll
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.admin import create_private_space
from app.auth import Principal, hash_password
from app.main import app
from app.models import UserMembership
from app.platform import batches, facts, welcome
from app.platform.fact_models import FirstBatchHistory, Workspace
from app.platform.models import User


def setup(root, *, switched=False):
    os.environ["APEX_DATABASE_URL"] = os.environ["APEX_TEST_API_DB_URL"]
    os.environ["APEX_MATERIAL_POLICY_FILE"] = str(root / "policy.json")
    os.environ["APEX_SNAPSHOT_DIR"] = str(root / "snapshots")
    login = root / ("switched.json" if switched else "account.json")
    credentials = dict(
        username="synthetic-" + secrets.token_hex(6), password=secrets.token_hex(20)
    )
    engine = create_engine(os.environ["APEX_TEST_DB_URL"])
    try:
        with Session(engine) as db, db.begin():
            space, team = create_private_space(db, credentials["username"], "synthetic")
            user = User(
                username=credentials["username"],
                display_name="测试队长",
                password_hash=hash_password(credentials["password"]),
            )
            db.add(user)
            db.flush()
            db.add(
                UserMembership(
                    user_id=user.id, space_id=space, team_id=team, role="maintainer"
                )
            )
            op = dict(
                op_slug="05-multilabelmarginloss",
                display_name="MultilabelMarginLoss",
                weight=2,
            )
            first = Workspace(space_id=space, team_id=team, ops=[op])
            db.add(first)
            if switched:
                actor = Principal(user.id, space, team, frozenset(), user_id=user.id)
                slug = op["op_slug"]
                facts.propose(
                    db,
                    actor,
                    facts.Knowledge(
                        op_slug=slug,
                        category="operator",
                        title="第一批待审结论",
                        content="小输入复测",
                        conditions="合成样例",
                        counterexample="不同边界",
                        evidence="四组输入",
                    ),
                )
                facts.reserve(
                    db, actor, facts.Reservation(op_slug=slug, hypothesis="第一批预约")
                )
                batches.create(
                    db,
                    actor,
                    batches.Create(
                        batch_id="b2",
                        name="第二批",
                        mode="public",
                        public_points=10,
                        total_points=50,
                    ),
                )
                first.read_only = True
            db.add(
                FirstBatchHistory(
                    space_id=space,
                    team_id=team,
                    op_slug=op["op_slug"],
                    kind="submission",
                    legacy_id=uuid4(),
                    data=dict(
                        submission_id="synthetic-v2-receipt",
                        track="main",
                        status="AC",
                        score=87,
                    ),
                )
            )
            enroll(space, user.id)
    finally:
        engine.dispose()
    login.write_text(json.dumps(credentials))
    return login, op["op_slug"]


def main():
    with tempfile.TemporaryDirectory() as tempdir, socket.socket() as sock:
        login, slug = setup(Path(tempdir))
        switched, _ = setup(Path(tempdir), switched=True)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        weather = welcome.Weather(
            temperature=23,
            low=18,
            high=25,
            condition="晴",
            kind="clear",
            observed_at=welcome._now(),
        )
        with patch.object(welcome, "_fetch", AsyncMock(return_value=weather)):
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(0.05)
                else:
                    raise RuntimeError("Test Hub failed to start")
                subprocess.run(
                    ["node", "--test", "tests/web_workbench_e2e.mjs"],
                    check=True,
                    timeout=120,
                    env={
                        **os.environ,
                        "APEX_SYNTHETIC_ORIGIN": f"http://127.0.0.1:{port}",
                        "APEX_SYNTHETIC_LOGIN": str(login),
                        "APEX_SYNTHETIC_SWITCHED_LOGIN": str(switched),
                        "APEX_SYNTHETIC_OP": slug,
                    },
                )
            finally:
                server.should_exit = True
                thread.join(timeout=5)


if __name__ == "__main__":
    main()
