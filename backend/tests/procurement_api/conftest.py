import pytest

from app.tests.pg import database


@pytest.fixture
def workspace_db():
    with database() as db:
        db.upgrade()
        yield db


@pytest.fixture
def sessions(workspace_db):
    return workspace_db.sessions
