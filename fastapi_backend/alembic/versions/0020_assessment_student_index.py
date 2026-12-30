"""An index behind the foreign key from an assessment to its student.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-29

Deleting a student makes the database look for assessments that still name them.
Neither SQLite nor PostgreSQL indexes a foreign key by itself, so that lookup
read all of ``assessment_sessions`` once per deleted student, and deleting a
session grew slower with every student ever assessed.

``if_not_exists`` because a pre-Alembic database may have been built from models
that already declare the index (see 0013).
"""

from __future__ import annotations

from alembic import op


revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_assessment_sessions_student", "assessment_sessions", ["student_id"], if_not_exists=True
    )


def downgrade() -> None:
    op.drop_index("idx_assessment_sessions_student", table_name="assessment_sessions")
