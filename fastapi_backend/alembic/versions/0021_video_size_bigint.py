"""A video's size may exceed 2 GB.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-30

``source_videos.size_bytes`` was a 32-bit integer on PostgreSQL, so recording a
video over 2,147,483,647 bytes failed. Joining several recordings that each fit
under the upload limit makes such a file.

PostgreSQL only: SQLite stores every integer in up to 64 bits already, and
altering the column there would rebuild the table for nothing. A downgrade fails,
changing nothing, while a video that needs the wider column is recorded.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def _alter(existing: sa.types.TypeEngine, new: sa.types.TypeEngine) -> None:
    if op.get_context().dialect.name == "postgresql":
        op.alter_column("source_videos", "size_bytes", existing_type=existing, type_=new, existing_nullable=True)


def upgrade() -> None:
    _alter(sa.Integer(), sa.BigInteger())


def downgrade() -> None:
    _alter(sa.BigInteger(), sa.Integer())
