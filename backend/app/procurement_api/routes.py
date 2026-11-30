"""Authenticated allocation history and independent operator publication intent."""
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, ConfigDict, Field

from app.dependencies import DB, require_operator_write, require_viewer
from app.models import User
from app.security import audit
from .service import allocation_for, historical_attempt, set_exposure


router = APIRouter(prefix="/api/workspace/models")


class ExposureChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    desired: bool
    expected_version: int = Field(ge=1, le=9_007_199_254_740_991)


@router.get("/{model}/allocation")
def allocation(model: str, db: DB, viewer: Annotated[User, Depends(require_viewer)]):
    return allocation_for(db, model)


@router.get("/{model}/allocation/history/{attempt_id}", dependencies=[Depends(require_viewer)])
def attempt(model: str, attempt_id: Annotated[int, Path(ge=1, le=9_007_199_254_740_991)], db: DB):
    return historical_attempt(db, model, attempt_id)


@router.put("/{model}/exposure")
def change_exposure(model: str, change: ExposureChange, db: DB,
                    actor: Annotated[User, Depends(require_operator_write)]):
    result = set_exposure(db, model, change.desired, change.expected_version)
    audit(db, actor.id, "exposure.enable" if change.desired else "exposure.disable", model)
    return {"exposure": result}
