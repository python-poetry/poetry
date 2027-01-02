from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import tomlrt

from poetry.toml.file import TOMLFile
from poetry.utils.env import EnvManager
from tests.console.commands.env.helpers import create_fake_venv


if TYPE_CHECKING:
    from pathlib import Path

    from cleo.testers.command_tester import CommandTester
    from pytest_mock import MockerFixture

    from poetry.utils.env import MockEnv
    from tests.helpers import PoetryTestApplication
    from tests.types import CommandTesterFactory


@pytest.fixture
def venv_activate_37(venv_cache: Path, venv_name: str) -> None:
    envs_file = TOMLFile(venv_cache / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)


@pytest.fixture
def tester(command_tester_factory: CommandTesterFactory) -> CommandTester:
    return command_tester_factory("env list")


def test_none_activated(
    tester: CommandTester,
    venvs_in_cache_dirs: list[str],
    mocker: MockerFixture,
    env: MockEnv,
) -> None:
    mocker.patch("poetry.utils.env.EnvManager.get", return_value=env)
    tester.execute()
    expected = "\n".join(venvs_in_cache_dirs)
    assert tester.io.fetch_output().strip() == expected


def test_activated(
    tester: CommandTester,
    venvs_in_cache_dirs: list[str],
    venv_cache: Path,
    venv_activate_37: None,
) -> None:
    tester.execute()
    expected = "\n".join(venvs_in_cache_dirs).replace("py3.7", "py3.7 (Activated)")
    assert tester.io.fetch_output().strip() == expected


def test_in_project_venv(
    tester: CommandTester, venvs_in_project_dir: list[str]
) -> None:
    tester.execute()
    expected = ".venv (Activated)\n"
    assert tester.io.fetch_output() == expected


def test_in_project_venv_no_explicit_config(
    tester: CommandTester, venvs_in_project_dir_none: list[str]
) -> None:
    tester.execute()
    expected = ".venv (Activated)\n"
    assert tester.io.fetch_output() == expected


def test_in_project_venv_is_false(
    tester: CommandTester, venvs_in_project_dir_false: list[str]
) -> None:
    tester.execute()
    expected = ""
    assert tester.io.fetch_output() == expected


@pytest.mark.parametrize("in_project", [None, False, True])
def test_foreign_venv(
    tester: CommandTester,
    app: PoetryTestApplication,
    venvs_in_cache_dirs: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_project: bool | None,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    app.poetry.config.merge({"virtualenvs": {"in-project": in_project}})
    foreign_venv = tmp_path / "foreign"
    create_fake_venv(foreign_venv)
    EnvManager(app.poetry).redirect_file.write(foreign_venv)

    tester.execute()

    expected = list(venvs_in_cache_dirs)
    if in_project is not False:
        expected.insert(0, "foreign (Activated)")
    assert tester.io.fetch_output().splitlines() == expected
