from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import AwareDatetime, Field
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, require_scope
from app.db import get_session
from app.errors import ApiError
from app.platform import dashboard, facts, ledger

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])
DB = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Writer = Annotated[Principal, Depends(require_scope("proposals:write"))]


class Text(facts.Input):
    text: str = Field(max_length=1500, pattern=r"^[^\x00]*$")


class Op(facts.Input):
    op_slug: facts.Slug
    board_id: facts.Slug | None = None
    display_name: facts.Required = Field(max_length=120)
    weight: int = Field(ge=1, le=100)


class Board(facts.Input):
    team_name: str = Field(max_length=120, pattern=r"^[^\x00]*$")
    ops: list[Op] | None = Field(default=None, max_length=100)


class Device(facts.Input):
    name: facts.Required = Field(max_length=80)
    occupant: str = Field(default="", max_length=80, pattern=r"^[^\x00]*$")


class Cookie(facts.Input):
    track: Literal["main", "probe"]
    expires_at: AwareDatetime


@router.get("")
def summary(db: DB, p: Reader):
    return dashboard.dashboard_summary(db, p)


@router.put("/announcement")
def announce(body: Text, db: DB, p: Maintainer):
    facts.workspace(db, p, lock=True).announcement = body.text
    ledger.audit(db, p, "announcement_changed")
    db.commit()
    return body


@router.put("/ops/{op_slug}/note")
def note(op_slug: facts.Slug, body: Text, db: DB, p: Writer):
    row = facts.workspace(db, p, lock=True)
    row.notes = {**row.notes, op_slug: body.text}
    ledger.audit(db, p, "note_changed", op_slug)
    db.commit()
    return body


@router.put("/board")
def bind(body: Board, db: DB, p: Maintainer):
    if body.ops is not None:
        dashboard.check_board_ids(db, p, body.ops)
    row = facts.workspace(db, p, lock=True)
    if body.ops is not None:
        if len({item.op_slug for item in body.ops}) != len(body.ops):
            raise ApiError(422, "DUPLICATE_OPERATOR", "请勿重复配置同一题")
        row.ops = [item.model_dump(exclude_none=True) for item in body.ops]
        row.standings = {}
    if row.team_name != body.team_name or body.ops is not None:
        row.team_name = body.team_name
        row.standings = {}
        row.trend = []
    ledger.audit(db, p, "board_changed")
    db.commit()
    return body


@router.post("/sync")
def sync(db: DB, p: Maintainer):
    result = dashboard.sync_board(db, p)
    db.commit()
    return result


@router.put("/device")
def device(body: Device, db: DB, p: Writer):
    dashboard.heartbeat(db, p, body.name, body.occupant)
    db.commit()
    return {"online": True}


@router.put("/cookie")
def cookie(body: Cookie, db: DB, p: Writer):
    facts.update_cookie(db, p, body.track, body.expires_at)
    db.commit()
    return {"updated": True}
