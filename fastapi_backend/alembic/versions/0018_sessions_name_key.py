"""Session-name uniqueness enforced by the database.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-06

``sessions.name_key`` holds ``session_name_key(name)`` and carries a UNIQUE
index, so two sessions can never share a name however a writer races. The
check used to be a full scan of every name under a global lock.

Data step: sessions are walked oldest first (``created_at``, ``id``); the
oldest holder of a key keeps its name, a later duplicate is suffixed `` 2``,
`` 3`` ... on its normalised name (cut so the result fits the name limit) and
never to a key any session already holds naturally. Null/blank names keep a
NULL key.

Plain ``add_column`` / ``create_index`` on purpose: ``batch_alter_table`` would
rebuild ``sessions`` on SQLite and drop its change-tracking triggers (see 0007,
0010).
"""

from __future__ import annotations

import re
import unicodedata

from alembic import context, op
import sqlalchemy as sa


revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

_TABLE = "sessions"
_INDEX = "uq_sessions_name_key"

# A frozen copy of app.domain.session_names as of this revision. Migrations do
# not import application code (the release builder loads this directory with no
# ``app`` on the path), and a later change to the rule must not rewrite history.
SESSION_NAME_MAX_LENGTH = 80
_WHITESPACE_RUN = re.compile(r"\s+")


def normalize_session_name(raw: object) -> str:
    text = unicodedata.normalize("NFC", str(raw or ""))
    text = _WHITESPACE_RUN.sub(" ", text).strip()
    return text[:SESSION_NAME_MAX_LENGTH].strip()


def session_name_key(name: object) -> str:
    return normalize_session_name(name).casefold()


def _has_column() -> bool:
    return any(c["name"] == "name_key" for c in sa.inspect(op.get_bind()).get_columns(_TABLE))


def _has_index() -> bool:
    return any(i["name"] == _INDEX for i in sa.inspect(op.get_bind()).get_indexes(_TABLE))


def _suffixed(base: str, index: int) -> str:
    suffix = f" {index}"
    return f"{base[: SESSION_NAME_MAX_LENGTH - len(suffix)]}{suffix}"


def _backfill() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, name FROM sessions ORDER BY created_at ASC, id ASC")
    ).fetchall()
    natural = {session_name_key(name) for _, name in rows if session_name_key(name)}
    used: set[str] = set()
    for sid, name in rows:
        key = session_name_key(name)
        if not key:
            continue
        new_name = name
        if key in used:
            base = normalize_session_name(name)
            index = 2
            while True:
                candidate = _suffixed(base, index)
                candidate_key = session_name_key(candidate)
                if candidate_key not in used and candidate_key not in natural:
                    break
                index += 1
            new_name, key = candidate, candidate_key
        used.add(key)
        bind.execute(
            sa.text("UPDATE sessions SET name = :name, name_key = :key WHERE id = :id"),
            {"name": new_name, "key": key, "id": sid},
        )


def upgrade() -> None:
    offline = context.is_offline_mode()
    if offline or not _has_column():
        op.add_column(_TABLE, sa.Column("name_key", sa.String(length=512), nullable=True))
    if not offline:
        _backfill()
    if offline or not _has_index():
        op.create_index(_INDEX, _TABLE, ["name_key"], unique=True)


def downgrade() -> None:
    offline = context.is_offline_mode()
    if offline or _has_index():
        op.drop_index(_INDEX, table_name=_TABLE)
    if offline or _has_column():
        op.drop_column(_TABLE, "name_key")
