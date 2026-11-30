from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from sqlalchemy import select

from .. import domain
from ..dependencies import DB, require_admin_write, require_operator_write, require_viewer
from ..models import ModelHistory, User
from ..schemas import ColorUpdate, EditModel, NewModel, Revision, ValidateModel
from ..security import audit

router = APIRouter(prefix="/api/workspace")
Operator = Annotated[User, Depends(require_operator_write)]
Admin = Annotated[User, Depends(require_admin_write)]


@router.get("/models", dependencies=[Depends(require_viewer)])
def models(db: DB):
    return domain.list_models(db)


@router.post("/models/validate", dependencies=[Depends(require_operator_write)])
def validate_model(data: ValidateModel):
    return domain.validate_model(data.model, data.protocol)


@router.get("/models/{model_id}", dependencies=[Depends(require_viewer)])
def model(model_id: str, db: DB):
    return {"model": domain.get_model(db, model_id)}


@router.get("/models/{model_id}/history", dependencies=[Depends(require_viewer)])
def model_history(model_id: str, db: DB):
    domain.get_model(db, model_id)
    items = db.scalars(
        select(ModelHistory)
        .where(ModelHistory.model == model_id)
        .order_by(ModelHistory.revision.desc())
        .limit(100)
    )
    return {
        "history": [
            {"revision": row.revision, "changed_at": row.changed_at, "snapshot": row.snapshot}
            for row in items
        ]
    }


def changed(db, actor, action, subject, result, request, tasks):
    audit(db, actor.id, action, subject)
    tasks.add_task(request.app.state.runtime.request_publish)
    return result


@router.post("/models", status_code=201)
def create_model(data: NewModel, request: Request, tasks: BackgroundTasks, db: DB, actor: Operator):
    result = domain.create_model(db, data.model_dump(exclude_unset=True))
    return changed(db, actor, "model.create", data.model, result, request, tasks)


@router.patch("/models/{model_id}")
def update_model(
    model_id: str, data: EditModel, request: Request, tasks: BackgroundTasks, db: DB, actor: Operator
):
    result = domain.update_model(db, model_id, data.model_dump(exclude_unset=True))
    return changed(db, actor, "model.update", model_id, result, request, tasks)


@router.delete("/models/{model_id}")
def delete_model(
    model_id: str, data: Revision, request: Request, tasks: BackgroundTasks, db: DB, actor: Operator
):
    result = domain.delete_model(db, model_id, data.model_dump())
    return changed(db, actor, "model.remove", model_id, result, request, tasks)


@router.get("/merchant-colors", dependencies=[Depends(require_viewer)])
def colors(db: DB):
    return domain.get_colors(db)


@router.put("/merchant-colors")
def set_colors(data: ColorUpdate, request: Request, tasks: BackgroundTasks, db: DB, actor: Admin):
    result = domain.set_colors(db, data.model_dump())
    return changed(db, actor, "colors.update", None, result, request, tasks)
