"""Job timestamps rewritten in one fixed width.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-10

The queue orders and compares ``jobs`` / ``job_attempts`` / ``job_events``
timestamps as the TEXT they are stored as. ``datetime.isoformat()`` drops the
fraction on a whole second, so rows hold both ``2026-01-01T00:00:05Z`` and
``2026-01-01T00:00:05.750000Z``, and the first sorts after the second. The app
now writes ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` only (``app.core.utils.fixed_utc_iso``);
this rewrites the rows already on disk into that form so string order is time
order for every row, old and new.

Data only, no DDL. A value that does not parse as ISO-8601 is left as it is.
Downgrade does nothing: the fixed-width form is what every earlier revision's
code already wrote on all but whole seconds, and it reads it the same way.
"""

from __future__ import annotations

from datetime import datetime, timezone

from alembic import context, op
import sqlalchemy as sa


revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

_COLUMNS = {
    "jobs": ("created_at", "queued_at", "started_at", "ended_at", "requeued_at", "locked_at", "updated_at"),
    "job_attempts": ("started_at", "ended_at"),
    "job_events": ("created_at",),
}


# A frozen copy of app.core.utils.normalize_utc_iso as of this revision.
# Migrations do not import application code (see 0018).
def _fixed_width(value: object) -> str | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    aware = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return aware.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _rewrite(table: str, columns: tuple[str, ...]) -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text(f"SELECT id, {', '.join(columns)} FROM {table}")).fetchall()
    for row in rows:
        changes = {}
        for column, value in zip(columns, row[1:]):
            if value is None:
                continue
            fixed = _fixed_width(value)
            if fixed is not None and fixed != value:
                changes[column] = fixed
        if changes:
            assignments = ", ".join(f"{column} = :{column}" for column in changes)
            bind.execute(sa.text(f"UPDATE {table} SET {assignments} WHERE id = :id"), {**changes, "id": row[0]})


def upgrade() -> None:
    if context.is_offline_mode():
        return
    for table, columns in _COLUMNS.items():
        _rewrite(table, columns)


def downgrade() -> None:
    pass
