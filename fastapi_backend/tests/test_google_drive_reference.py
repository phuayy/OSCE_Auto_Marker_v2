"""What a pasted Google Drive link names.

The server only ever calls the Drive API with an id it read out of the link
itself (never the link), so this parser is the whole boundary between a
user's text and the one outbound host Drive import talks to. Anything that is
not a Drive link, or whose id is not the shape Drive mints, is refused here.
"""

from __future__ import annotations

import pytest

from app.domain.drive_reference import DriveReference, DriveReferenceKind, parse_drive_reference

FILE_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz_-012"
FOLDER_ID = "1nvP7EfJ_O-CM44Pz6VhcyDpNVwnrR9hQ"


@pytest.mark.parametrize(
    "text",
    [
        f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
        f"https://drive.google.com/file/d/{FILE_ID}",
        f"https://drive.google.com/file/u/1/d/{FILE_ID}/view",
        f"https://drive.google.com/open?id={FILE_ID}",
        f"https://drive.google.com/uc?id={FILE_ID}&export=download",
        f"https://docs.google.com/file/d/{FILE_ID}/edit",
        f"  https://drive.google.com/file/d/{FILE_ID}/view  ",
    ],
)
def test_file_links_name_the_file(text: str) -> None:
    assert parse_drive_reference(text) == DriveReference(id=FILE_ID, kind=DriveReferenceKind.FILE)


@pytest.mark.parametrize(
    "text",
    [
        f"https://drive.google.com/drive/folders/{FOLDER_ID}",
        f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing",
        f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
        f"https://drive.google.com/folderview?id={FOLDER_ID}",
    ],
)
def test_folder_links_name_the_folder(text: str) -> None:
    assert parse_drive_reference(text) == DriveReference(id=FOLDER_ID, kind=DriveReferenceKind.FOLDER)


def test_a_bare_id_is_accepted_without_a_kind() -> None:
    assert parse_drive_reference(FILE_ID) == DriveReference(id=FILE_ID, kind=DriveReferenceKind.UNKNOWN)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "https://example.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view",
        "https://drive.google.com.evil.example/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view",
        "http://169.254.169.254/latest/meta-data",
        "https://drive.google.com/drive/my-drive",
        "https://drive.google.com/file/d/short/view",
        "https://drive.google.com/file/d/../../etc/passwd/view",
        "file:///etc/passwd",
        "not a link at all",
        "1AbC/../x",
        "x" * 400,
    ],
)
def test_anything_else_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        parse_drive_reference(text)


_FIXTURE = __import__("json").loads(
    (__import__("pathlib").Path(__file__).resolve().parents[2] / "test/fixtures/drive_references.json").read_text()
)


@pytest.mark.parametrize("case", _FIXTURE["valid"], ids=lambda case: case["text"].strip()[:60])
def test_the_shared_fixture_parses_the_same_here_as_in_the_browser(case) -> None:
    assert parse_drive_reference(case["text"]) == DriveReference(id=case["id"], kind=DriveReferenceKind(case["kind"]))


@pytest.mark.parametrize("text", _FIXTURE["invalid"])
def test_the_shared_fixture_refuses_the_same_links(text) -> None:
    with pytest.raises(ValueError):
        parse_drive_reference(text)
