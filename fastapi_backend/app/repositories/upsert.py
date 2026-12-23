from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.database.orm import OrmDatabase


def insert_for(database: OrmDatabase, model: Any):
    """The INSERT of the database's own dialect, because SQLAlchemy's generic
    one has no ``ON CONFLICT``. A row two requests may both be the first to
    write needs it: reading first and inserting when nothing was found lets
    both insert, and the second fails on the key."""
    insert = pg_insert if database.engine.dialect.name == "postgresql" else sqlite_insert
    return insert(model.__table__)
