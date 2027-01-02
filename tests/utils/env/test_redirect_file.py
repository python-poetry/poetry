from __future__ import annotations

import os

from typing import TYPE_CHECKING

import pytest

from poetry.utils._compat import WINDOWS
from poetry.utils.env.redirect_file import InvalidRedirectFileError
from poetry.utils.env.redirect_file import RedirectFile


if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def path(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    return project / ".venv"


@pytest.mark.parametrize("newline", ["", "\n", "\r\n"])
def test_read_absolute(path: Path, tmp_path: Path, newline: str) -> None:
    target = tmp_path / "vénv with space"
    path.write_bytes(f"{target}{newline}".encode())

    assert RedirectFile(path).read() == target


def test_read_posix_separators(path: Path, tmp_path: Path) -> None:
    path.write_bytes((tmp_path / "foo" / "bar").as_posix().encode())

    assert RedirectFile(path).read() == tmp_path / "foo" / "bar"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (".tox/dev", "project/.tox/dev"),
        ("../target", "target"),
        ("foo/..", "project"),
    ],
)
def test_read_relative(path: Path, tmp_path: Path, content: str, expected: str) -> None:
    path.write_bytes(content.encode())

    assert RedirectFile(path).read() == tmp_path.resolve() / expected


@pytest.mark.skipif(WINDOWS, reason="Symlinks may require privileges")
def test_read_relative_to_physical_location(path: Path, tmp_path: Path) -> None:
    physical = tmp_path / "some" / "project" / ".venv"
    physical.parent.mkdir(parents=True)
    physical.write_bytes(b"../target")
    path.symlink_to(physical)

    assert RedirectFile(path).read() == tmp_path.resolve() / "some" / "target"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "empty"),
        (b"\n", "empty"),
        (b"\r\n", "empty"),
        (b"/foo\n\n", "more than one line"),
        (b"/foo\n/bar", "more than one line"),
        (b"/foo\r", "more than one line"),
        (b"\xef\xbb\xbf/foo", "byte order mark"),
        (b"/f\xff", "UTF-8"),
        ("/foo".encode("utf-16"), "UTF-8"),
        (b"/f\0oo", "null character"),
    ],
)
def test_read_invalid(path: Path, content: bytes, reason: str) -> None:
    path.write_bytes(content)

    with pytest.raises(InvalidRedirectFileError, match=reason):
        RedirectFile(path).read()


def test_read_missing_file(path: Path) -> None:
    with pytest.raises(InvalidRedirectFileError, match="cannot be read"):
        RedirectFile(path).read()


@pytest.mark.parametrize("existing", [None, b"", b"/some/longer/path/than/before\n"])
def test_write(path: Path, tmp_path: Path, existing: bytes | None) -> None:
    if existing is not None:
        path.write_bytes(existing)
    target = tmp_path / "vénv"

    RedirectFile(path).write(target)

    assert path.read_bytes() == f"{target}\n".encode()
    assert RedirectFile(path).read() == target
    assert list(path.parent.iterdir()) == [path]


def test_write_does_not_touch_up_to_date_file(path: Path, tmp_path: Path) -> None:
    file = RedirectFile(path)
    file.write(tmp_path)
    os.utime(path, (1, 1))

    file.write(tmp_path)

    assert path.stat().st_mtime == 1


def test_write_does_not_replace_directory(path: Path, tmp_path: Path) -> None:
    path.mkdir()

    with pytest.raises(IsADirectoryError):
        RedirectFile(path).write(tmp_path)

    assert path.is_dir()


@pytest.mark.skipif(WINDOWS, reason="Symlinks may require privileges")
def test_write_does_not_replace_symlink(path: Path, tmp_path: Path) -> None:
    path.symlink_to(tmp_path / "missing")

    with pytest.raises(FileExistsError):
        RedirectFile(path).write(tmp_path)

    assert path.is_symlink()
    assert not (tmp_path / "missing").exists()


def test_write_line_break_in_path(path: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="line break"):
        RedirectFile(path).write(tmp_path / "foo\nbar")

    assert not path.exists()
