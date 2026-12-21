"""Exercise actual runtime RLS rather than the migration owner."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.admin import create_private_space
from app.models import UserMembership
from app.platform.models import CouncilNotebook, CouncilRound, CouncilThread, User


@pytest.fixture
def council_db():
    if not os.getenv("APEX_TEST_API_DB_URL"):
        pytest.skip("requires tests/integration.sh")
    admin = create_engine(os.environ["APEX_TEST_DB_URL"])
    api = create_engine(os.environ["APEX_TEST_API_DB_URL"])
    with Session(admin) as s, s.begin():
        key = uuid4().hex
        space, team = create_private_space(s, "test-" + key, "team-" + key)
        owners = []
        for i in range(2):
            u = User(
                username=f"test-{key}-{i}",
                display_name="Synthetic",
                password_hash="disabled",
            )
            s.add(u)
            s.flush()
            owner = dict(space_id=space, team_id=team, user_id=u.id)
            s.add(UserMembership(**owner))
            owners.append(owner)
    yield admin, api, owners
    api.dispose()
    admin.dispose()


def bind(s, owner):
    for k, v in owner.items():
        s.execute(
            text("SELECT set_config(:k,:v,true)"), {"k": "apex." + k, "v": str(v)}
        )


def test_private_council_storage(council_db):
    admin, api, (one, two) = council_db
    with Session(api) as s, s.begin():
        bind(s, one)
        note = CouncilNotebook(**one, op_slug="op", bucket_key="B1", note="synthetic")
        s.add(note)
        s.flush()
        thread = CouncilThread(**one, notebook_id=note.id)
        s.add(thread)
        s.flush()
        s.add(
            CouncilRound(
                **one,
                thread_id=thread.id,
                request_id=uuid4(),
                question="test",
                participants=["commander"],
                revision=0,
                evidence="v",
            )
        )
        book_id = note.id
    for owner in ({}, two, {**one, "space_id": uuid4()}, {**one, "team_id": uuid4()}):
        with Session(api) as s, s.begin():
            bind(s, owner)
            for cls in (CouncilNotebook, CouncilThread, CouncilRound):
                assert s.scalar(select(cls)) is None
    with pytest.raises(IntegrityError), Session(api) as s, s.begin():
        bind(s, two)
        s.add(CouncilThread(**two, notebook_id=book_id))
        s.flush()
    with Session(admin) as s, s.begin():
        s.delete(s.get(UserMembership, one))
        s.flush()
        assert s.get(CouncilNotebook, book_id) is None
