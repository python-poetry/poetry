from __future__ import annotations

import shutil
import sys

from typing import TYPE_CHECKING
from typing import Any

import pytest

from poetry.console.exceptions import PoetryConsoleError
from poetry.factory import Factory
from poetry.utils._compat import WINDOWS
from poetry.utils.env import EnvManager
from poetry.utils.env.python import Python
from poetry.utils.env.python.exceptions import InvalidCurrentPythonVersionError
from poetry.utils.env.redirect_file import RedirectFile


if TYPE_CHECKING:
    from pathlib import Path

    from cleo.io.buffered_io import BufferedIO
    from pytest_mock import MockerFixture

    from poetry.config.config import Config
    from poetry.poetry import Poetry

MINOR = f"{sys.version_info[0]}.{sys.version_info[1]}"


def build_venv(path: Path, **_: Any) -> None:
    """Create something that looks like a venv without the cost of a real one."""
    bin_dir = path / ("Scripts" if WINDOWS else "bin")
    bin_dir.mkdir(parents=True)
    (path / "pyvenv.cfg").write_text(f"home = {sys.prefix}\n", encoding="utf-8")
    (bin_dir / ("python.exe" if WINDOWS else "python")).touch()


@pytest.fixture(autouse=True)
def setup(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
    for var in ("VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"):
        monkeypatch.delenv(var, raising=False)
    python = Python.get_system_python()
    mocker.patch.object(Python, "get_preferred_python", return_value=python)
    mocker.patch.object(Python, "get_by_name", return_value=python)
    mocker.patch.object(EnvManager, "build_venv", side_effect=build_venv)
    mocker.patch(
        "poetry.utils.env.virtual_env.VirtualEnv.version_info",
        new_callable=mocker.PropertyMock,
        return_value=tuple(sys.version_info),
    )


@pytest.fixture
def venvs_path(tmp_path: Path, config: Config) -> Path:
    path = tmp_path / "venvs"
    path.mkdir()
    config.merge({"virtualenvs": {"path": str(path)}})
    return path


@pytest.fixture
def own_venv(manager: EnvManager, venvs_path: Path) -> Path:
    """Path of the venv that Poetry uses by default. (It is not created.)"""
    return venvs_path / f"{manager.base_env_name}-py{MINOR}"


@pytest.fixture
def foreign_venv(tmp_path: Path) -> Path:
    path = tmp_path / "foreign"
    build_venv(path)
    return path


@pytest.fixture
def redirect(manager: EnvManager) -> RedirectFile:
    return manager.redirect_file


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("in_project", [None, False, True])
@pytest.mark.parametrize("enabled", [None, False, True])
def test_create_venv_writes_redirect_file(
    manager: EnvManager,
    config: Config,
    own_venv: Path,
    redirect: RedirectFile,
    exists: bool,
    in_project: bool | None,
    enabled: bool | None,
) -> None:
    config.merge({"virtualenvs": {"in-project": in_project}})
    if enabled is not None:
        config.merge({"virtualenvs": {"write-redirect-file": enabled}})
    if exists:
        build_venv(own_venv)

    manager.create_venv()

    if in_project:
        assert redirect.path.is_dir() is not exists
        assert not redirect.exists()
    elif enabled is False:
        assert not redirect.path.exists()
    else:
        assert redirect.read() == own_venv


@pytest.mark.parametrize("explicit", [False, True])
def test_redirect_file_does_not_replace_directory(
    manager: EnvManager,
    config: Config,
    own_venv: Path,
    redirect: RedirectFile,
    explicit: bool,
) -> None:
    config.merge({"virtualenvs": {"in-project": False}})
    build_venv(redirect.path)

    manager.activate("python") if explicit else manager.create_venv()

    assert own_venv.is_dir()
    assert redirect.path.is_dir()


def test_get_does_not_write_redirect_file(
    manager: EnvManager, own_venv: Path, redirect: RedirectFile
) -> None:
    build_venv(own_venv)

    assert manager.get().path == own_venv
    assert not redirect.path.exists()


def test_no_redirect_file_if_creation_is_disabled(
    manager: EnvManager, config: Config, own_venv: Path, redirect: RedirectFile
) -> None:
    config.merge({"virtualenvs": {"create": False}})
    build_venv(own_venv)

    manager.create_venv()

    assert not redirect.path.exists()


@pytest.mark.parametrize("active", ["own", "foreign"])
def test_no_redirect_file_for_activated_venv(
    manager: EnvManager,
    own_venv: Path,
    foreign_venv: Path,
    redirect: RedirectFile,
    monkeypatch: pytest.MonkeyPatch,
    active: str,
) -> None:
    build_venv(own_venv)
    path = own_venv if active == "own" else foreign_venv
    monkeypatch.setenv("VIRTUAL_ENV", str(path))

    assert manager.create_venv().path == path
    assert not redirect.path.exists()


def test_activated_venv_takes_precedence_over_redirect_file(
    manager: EnvManager,
    foreign_venv: Path,
    redirect: RedirectFile,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect.write(foreign_venv)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "active"))

    assert manager.get().path == tmp_path / "active"


def test_own_redirect_file_is_updated_but_not_used(
    manager: EnvManager, own_venv: Path, redirect: RedirectFile, io: BufferedIO
) -> None:
    other = own_venv.with_name(f"{manager.base_env_name}-py3.1")
    build_venv(other)
    build_venv(own_venv)
    redirect.write(other)

    assert manager.create_venv().path == own_venv
    assert redirect.read() == own_venv
    assert other.is_dir()
    assert not io.fetch_error()


def test_activate_writes_redirect_file(
    manager: EnvManager, own_venv: Path, redirect: RedirectFile
) -> None:
    assert manager.activate("python").path == own_venv
    assert redirect.read() == own_venv


@pytest.mark.parametrize("in_project", [None, False, True])
def test_foreign_redirect_file(
    manager: EnvManager,
    config: Config,
    own_venv: Path,
    foreign_venv: Path,
    redirect: RedirectFile,
    in_project: bool | None,
) -> None:
    config.merge({"virtualenvs": {"in-project": in_project}})
    redirect.write(foreign_venv)

    env = manager.create_venv()

    assert env.path == (own_venv if in_project is False else foreign_venv)
    assert redirect.read() == foreign_venv
    assert foreign_venv not in [e.path for e in manager.list()]


@pytest.mark.parametrize("in_project", [None, False, True])
def test_activate_replaces_foreign_redirect_file(
    manager: EnvManager,
    config: Config,
    own_venv: Path,
    foreign_venv: Path,
    redirect: RedirectFile,
    in_project: bool | None,
) -> None:
    config.merge({"virtualenvs": {"in-project": in_project}})
    redirect.write(foreign_venv)

    env = manager.activate("python")

    if in_project:
        assert env.path == redirect.path
        assert redirect.path.is_dir()
    else:
        assert env.path == own_venv
        assert redirect.read() == own_venv
    assert (foreign_venv / "pyvenv.cfg").exists()


def test_activate_is_effective_if_writing_is_disabled(
    manager: EnvManager,
    config: Config,
    own_venv: Path,
    foreign_venv: Path,
    redirect: RedirectFile,
) -> None:
    config.merge({"virtualenvs": {"write-redirect-file": False}})
    redirect.write(foreign_venv)
    assert manager.get().path == foreign_venv

    assert manager.activate("python").path == own_venv
    assert redirect.read() == foreign_venv

    manager.deactivate()
    assert manager.get(reload=True).path == foreign_venv


def test_foreign_venv_with_unsupported_python(
    manager: EnvManager, poetry: Poetry, foreign_venv: Path, redirect: RedirectFile
) -> None:
    redirect.write(foreign_venv)
    poetry.package.python_versions = "<3"

    with pytest.raises(InvalidCurrentPythonVersionError):
        manager.create_venv()

    assert foreign_venv.is_dir()
    assert redirect.read() == foreign_venv


def test_redirect_file_of_copied_project(
    manager: EnvManager,
    poetry: Poetry,
    own_venv: Path,
    tmp_path: Path,
    io: BufferedIO,
) -> None:
    manager.create_venv()
    copy = tmp_path / "copy"
    shutil.copytree(poetry.file.path.parent, copy)
    copy_manager = EnvManager(Factory().create_poetry(copy), io)
    assert copy_manager.redirect_file.read() == own_venv
    io.fetch_error()

    env = copy_manager.create_venv()

    assert env.path.name == f"{copy_manager.base_env_name}-py{MINOR}"
    assert env.path != own_venv
    assert copy_manager.redirect_file.read() == env.path
    assert "virtual environment of another project" in io.fetch_error()


@pytest.mark.parametrize("kind", ["empty", "missing", "no_venv", "broken"])
def test_invalid_redirect_file(
    manager: EnvManager,
    own_venv: Path,
    foreign_venv: Path,
    redirect: RedirectFile,
    io: BufferedIO,
    kind: str,
) -> None:
    redirect.write(foreign_venv)
    if kind == "empty":
        redirect.path.write_bytes(b"")
    elif kind == "missing":
        shutil.rmtree(foreign_venv)
    elif kind == "no_venv":
        (foreign_venv / "pyvenv.cfg").unlink()
    else:
        shutil.rmtree(foreign_venv / ("Scripts" if WINDOWS else "bin"))
    content = redirect.path.read_bytes()

    assert manager.create_venv().path == own_venv
    assert manager.get(reload=True).path == own_venv
    assert redirect.path.read_bytes() == content
    assert io.fetch_error().count("Ignoring it.") == 1

    manager.activate("python")
    assert redirect.read() == own_venv


@pytest.mark.parametrize("explicit", [False, True])
def test_write_error_is_not_fatal(
    manager: EnvManager,
    own_venv: Path,
    redirect: RedirectFile,
    io: BufferedIO,
    mocker: MockerFixture,
    explicit: bool,
) -> None:
    mocker.patch.object(RedirectFile, "write", side_effect=PermissionError("nope"))

    env = manager.activate("python") if explicit else manager.create_venv()

    assert env.path == own_venv
    assert not redirect.path.exists()
    assert ("Could not write" in io.fetch_error()) is explicit


@pytest.mark.parametrize("in_project", [None, False])
def test_activate_fails_if_foreign_redirect_file_cannot_be_overwritten(
    manager: EnvManager,
    config: Config,
    own_venv: Path,
    foreign_venv: Path,
    redirect: RedirectFile,
    mocker: MockerFixture,
    in_project: bool | None,
) -> None:
    config.merge({"virtualenvs": {"in-project": in_project}})
    redirect.write(foreign_venv)
    mocker.patch.object(RedirectFile, "write", side_effect=PermissionError("nope"))

    if in_project is False:
        # The redirect file is ignored so that activation is effective nevertheless.
        assert manager.activate("python").path == own_venv
        assert manager.envs_file.exists()
    else:
        with pytest.raises(PoetryConsoleError, match="takes precedence"):
            manager.activate("python")
        assert not manager.envs_file.exists()
        assert manager.get(reload=True).path == foreign_venv

    assert redirect.read() == foreign_venv


def test_deactivate_removes_own_redirect_file(
    manager: EnvManager, own_venv: Path, redirect: RedirectFile
) -> None:
    manager.activate("python")
    assert redirect.exists()

    manager.deactivate()

    assert not redirect.path.exists()
    assert own_venv.is_dir()


def test_remove_removes_matching_redirect_file_only(
    manager: EnvManager, own_venv: Path, redirect: RedirectFile
) -> None:
    other = own_venv.with_name(f"{manager.base_env_name}-py3.1")
    build_venv(other)
    manager.create_venv()

    manager.remove(other.name)
    assert redirect.read() == own_venv

    manager.remove(own_venv.name)
    assert not redirect.path.exists()


@pytest.mark.parametrize("by_name", [False, True])
def test_remove_removes_redirect_file_before_venv(
    manager: EnvManager,
    own_venv: Path,
    redirect: RedirectFile,
    mocker: MockerFixture,
    by_name: bool,
) -> None:
    manager.create_venv()
    assert redirect.exists()
    mocker.patch.object(EnvManager, "remove_venv", side_effect=PermissionError("nope"))

    with pytest.raises(PermissionError):
        manager.remove(own_venv.name if by_name else MINOR)

    assert not redirect.path.exists()
