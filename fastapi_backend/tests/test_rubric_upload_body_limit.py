"""A communication rubric PDF is held to the PDF limit, not to the generic body cap.

Driven through the real middleware stack: the cap sits in front of the routes,
so a test that skips it cannot see a 3 MB rubric refused.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import build_app
from tests.test_routes import build_test_client


MB = 1024 * 1024
UPLOAD = "/api/admin/communication-rubric"
UPLOADS = [UPLOAD, f"{UPLOAD}/drafts?mode=auto"]


@pytest.fixture
def admin(tmp_path) -> TestClient:
    container = build_test_client(tmp_path, max_pdf_upload_mb=4).app.state.container
    app = build_app(container.settings)
    app.state.container = container
    client = TestClient(app)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def _pdf(size: int) -> dict:
    return {"rubric": ("rubric.pdf", b"%PDF-1.4\n".ljust(size, b"0"), "application/pdf")}


@pytest.mark.parametrize("url", UPLOADS)
def test_a_pdf_within_the_pdf_limit_reaches_the_parser(admin, url) -> None:
    for size in (3 * MB, 4 * MB):  # the second leaves the multipart envelope over the limit
        response = admin.post(url, files=_pdf(size))
        assert response.status_code not in {404, 405, 413}, response.text


@pytest.mark.parametrize("url", UPLOADS)
def test_a_pdf_just_over_the_limit_is_refused_by_the_service(admin, url) -> None:
    """Inside the envelope allowance, so only the check on the file's own bytes can refuse it."""
    response = admin.post(url, files=_pdf(4 * MB + 1))
    assert response.status_code >= 400 and "4 MB" in response.json()["error"], response.text


@pytest.mark.parametrize("url", UPLOADS)
def test_a_body_far_over_the_limit_is_refused_before_it_is_read(admin, url) -> None:
    response = admin.post(url, files=_pdf(5 * MB))
    assert response.status_code == 413
    assert response.json()["error"] == "Communication rubric exceeds the 4 MB limit."


@pytest.mark.parametrize(
    ("method", "url"), [("PUT", UPLOAD), ("POST", f"{UPLOAD}/reset"), ("POST", f"{UPLOAD}/versions/x/restore")]
)
def test_the_other_rubric_routes_keep_the_generic_cap(admin, method, url) -> None:
    response = admin.request(method, url, content=b"x" * (3 * MB))
    assert response.status_code == 413
    assert response.json()["error"] == "Request body exceeds the 2 MB limit."
