from __future__ import annotations

import subprocess

from typing import TYPE_CHECKING

import pytest

from poetry.exceptions import PoetryError
from poetry.utils.env import NullEnv
from poetry.utils.pip import pip_install


if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture

    from poetry.utils.env import VirtualEnv
    from tests.types import FixtureDirGetter


def test_pip_install_successful(
    tmp_path: Path, tmp_venv: VirtualEnv, fixture_dir: FixtureDirGetter
) -> None:
    file_path = fixture_dir("distributions/demo-0.1.0-py2.py3-none-any.whl")
    result = pip_install(file_path, tmp_venv)

    assert "Successfully installed demo-0.1.0" in result


def test_pip_install_with_keyboard_interrupt(
    tmp_path: Path,
    tmp_venv: VirtualEnv,
    fixture_dir: FixtureDirGetter,
    mocker: MockerFixture,
) -> None:
    file_path = fixture_dir("distributions/demo-0.1.0-py2.py3-none-any.whl")
    mocker.patch("subprocess.run", side_effect=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        pip_install(file_path, tmp_venv)
    subprocess.run.assert_called_once()  # type: ignore[attr-defined]


def test_pip_install_directory(tmp_path: Path) -> None:
    env = NullEnv()

    pip_install(tmp_path, env)

    [command] = env.executed
    assert "--use-pep517" in command
    assert "--no-deps" in command
    assert "-e" not in command
    assert command[-1] == str(tmp_path)


def test_pip_install_editable_directory(tmp_path: Path) -> None:
    env = NullEnv()

    pip_install(tmp_path, env, editable=True, upgrade=True)

    [command] = env.executed
    assert "--use-pep517" not in command
    assert "--upgrade" in command
    assert command[-2:] == ["-e", str(tmp_path)]


def test_pip_install_editable_rejects_file(tmp_path: Path) -> None:
    env = NullEnv()
    archive = tmp_path / "demo.tar.gz"
    archive.touch()

    with pytest.raises(PoetryError, match="Cannot install non directory dependencies"):
        pip_install(archive, env, editable=True)

    assert not env.executed
