"""AST guard for the status vocabulary contract (CLAUDE.md, "Session write
contract" — the same discipline applies to jobs, pipeline steps, uploads and
clip exports): every one of those status values lives in ``app/domain/*`` and
is imported, never re-spelled as a bare string literal at a call site.

This scans every module under ``app/`` (excluding ``app/domain/`` itself,
which *is* the vocabulary) for a string literal that collides with one of the
status enums, used in a way that reads or writes a status. A status is
``something["status"]``, ``something.get("status")``, ``something.status`` or a
plain variable called ``status``; the literal is flagged when it is

  (a) assigned to one (``x["status"] = "processing"``);
  (b) the value of a ``"status"`` key in a dict literal, or of a ``status=``
      keyword argument;
  (c) the other operand of a comparison with one;
  (d) an element of a set/list/tuple literal it is tested against, with
      ``in``/``not in`` or SQLAlchemy's ``.in_()``/``.not_in()``.

A conditional expression (``"succeeded" if ok else "failed"``) is looked into.

The forbidden set is derived from the enums themselves so it can never drift
out of sync with them. The same word ("completed", "failed", "queued", ...)
is a member of several enums at once — the point of the test is that a bare
literal is never used for *any* of them, not that we guess which one.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.domain.communication_rubric import RubricVersionStatus
from app.domain.enums import ClipExportStatus, StepStatus, UploadStatus, WebhookDeliveryStatus
from app.domain.jobs import JobStatus
from app.domain.sessions import SessionStatus
from app.domain.users import UserStatus

# fastapi_backend/app
APP_ROOT = Path(__file__).resolve().parents[1] / "app"
# app/domain/ *is* the vocabulary; everything else must import from it.
DOMAIN_ROOT = APP_ROOT / "domain"

FORBIDDEN_LITERALS: frozenset[str] = frozenset(
    str(member.value)
    for enum_cls in (
        SessionStatus,
        JobStatus,
        StepStatus,
        UploadStatus,
        ClipExportStatus,
        UserStatus,
        RubricVersionStatus,
        WebhookDeliveryStatus,
    )
    for member in enum_cls
)

# (relative/path.py, "literal") pairs reviewed and accepted as NOT a
# re-spelling of this app's session/job/step/upload/clip-export vocabulary.
# Every entry names why, so a *new* hit at the same spot is a deliberate
# reversal to review, not a mechanical suppression.
ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        # Hatchet's own task-return convention, surfaced only in the Hatchet
        # dashboard/SDK — nothing in this app reads the dict back, so it is
        # not this app's SessionStatus/JobStatus/StepStatus vocabulary.
        ("app/queue/hatchet_tasks.py", "completed"),
    }
)


def _is_status_subscript(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "status"
    )


def _is_status_get_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "status"
    )


def _is_status_access(node: ast.AST) -> bool:
    return (
        _is_status_subscript(node)
        or _is_status_get_call(node)
        or (isinstance(node, ast.Attribute) and node.attr == "status")
        or (isinstance(node, ast.Name) and node.id == "status")
    )


class _StatusLiteralVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.hits: list[tuple[int, str]] = []

    def _flag(self, node: ast.AST) -> None:
        if isinstance(node, ast.IfExp):
            self._flag(node.body)
            self._flag(node.orelse)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in FORBIDDEN_LITERALS:
            self.hits.append((node.lineno, node.value))

    def visit_Assign(self, node: ast.Assign) -> None:
        # (a) x["status"] = "literal"
        if any(_is_status_access(target) for target in node.targets):
            self._flag(node.value)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        # (b) f(status="literal")
        for keyword in node.keywords:
            if keyword.arg == "status":
                self._flag(keyword.value)
        # (d) Record.status.in_(["a", "b"])
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("in_", "not_in") and _is_status_access(node.func.value):
            for argument in node.args:
                for elt in getattr(argument, "elts", ()):
                    self._flag(elt)
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        # (b) {"status": "literal", ...}
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and key.value == "status":
                self._flag(value)
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        operands = [node.left, *node.comparators]
        for left, op, right in zip(operands, node.ops, operands[1:]):
            if isinstance(op, (ast.In, ast.NotIn)):
                # (d) something["status"] in {"a", "b"} / not in [...]
                if _is_status_access(left) and isinstance(right, (ast.List, ast.Tuple, ast.Set)):
                    for elt in right.elts:
                        self._flag(elt)
                elif _is_status_access(right):
                    self._flag(left)
            else:
                # (c) something["status"] == "literal" (either operand order)
                if _is_status_access(left):
                    self._flag(right)
                if _is_status_access(right):
                    self._flag(left)
        self.generic_visit(node)


def _hits(source: str) -> list[str]:
    visitor = _StatusLiteralVisitor()
    visitor.visit(ast.parse(source))
    return [literal for _line, literal in visitor.hits]


@pytest.mark.parametrize(
    "offender",
    [
        'x["status"] = "failed"',
        'row.status = "failed"',
        '{"status": "failed"}',
        'record(status="failed")',
        'record(status=done if ok else "failed")',
        'x.get("status") == "failed"',
        '0 if status == "failed" else 1',
        'x["status"] in {"failed"}',
        'Record.status.in_(["failed"])',
    ],
)
def test_the_guard_sees_every_way_a_status_is_spelled(offender) -> None:
    assert _hits(offender) == ["failed"]


def _iter_scanned_files() -> list[Path]:
    files = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        if path.is_relative_to(DOMAIN_ROOT):
            continue
        files.append(path)
    return files


def test_status_vocabulary_is_never_respelled() -> None:
    project_root = APP_ROOT.parent
    failures: list[str] = []
    for path in _iter_scanned_files():
        rel = path.relative_to(project_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _StatusLiteralVisitor()
        visitor.visit(tree)
        for lineno, literal in visitor.hits:
            if (rel, literal) in ALLOWLIST:
                continue
            failures.append(f'{rel}:{lineno}: "{literal}"')

    assert not failures, (
        "Bare status-string literal(s) found where an enum from app/domain "
        "(SessionStatus, JobStatus, StepStatus, UploadStatus, ClipExportStatus, UserStatus, "
        "RubricVersionStatus, WebhookDeliveryStatus) "
        "must be imported and used instead:\n" + "\n".join(failures)
    )
