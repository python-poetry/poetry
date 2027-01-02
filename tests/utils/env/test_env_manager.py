from __future__ import annotations

import json
import logging
import os
import sys

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
import tomlrt

from poetry.core.constraints.version import Version

from poetry.config.config import Config
from poetry.console.exceptions import PoetryConsoleError
from poetry.toml.file import TOMLFile
from poetry.utils.env import GET_PYTHON_VERSION_ONELINER
from poetry.utils.env import EnvManager
from poetry.utils.env import IncorrectEnvError
from poetry.utils.env import VirtualEnv
from poetry.utils.env.env_manager import EnvsFile
from poetry.utils.env.python.exceptions import InvalidCurrentPythonVersionError
from poetry.utils.env.python.exceptions import NoCompatiblePythonVersionFoundError
from poetry.utils.env.python.exceptions import PythonVersionNotFoundError
from poetry.utils.env.script_strings import GET_ENVIRONMENT_DATA
from poetry.utils.helpers import remove_directory


if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from unittest.mock import MagicMock

    from cleo.io.buffered_io import BufferedIO
    from pytest import LogCaptureFixture
    from pytest_mock import MockerFixture

    from poetry.poetry import Poetry
    from tests.conftest import Config
    from tests.types import FixtureDirGetter
    from tests.types import MockedPythonRegister
    from tests.types import ProjectFactory

VERSION_3_7_1 = Version.parse("3.7.1")


def build_venv(path: Path | str, **__: Any) -> None:
    os.mkdir(str(path))


def check_output_wrapper(
    version: Version = VERSION_3_7_1,
) -> Callable[[list[str], Any, Any], str]:
    def check_output(cmd: list[str], *args: Any, **kwargs: Any) -> str:
        # cmd is a list, like ["python", "-c", "do stuff"]
        python_cmd = cmd[-1]
        if '"marker_env": env' in python_cmd:
            return json.dumps(
                {
                    "base_prefix": sys.base_prefix,
                    "marker_env": {
                        "version_info": [
                            version.major,
                            version.minor,
                            version.patch,
                        ],
                        "platform_python_implementation": "CPython",
                        "free_threading": False,
                    },
                    "paths": {},
                }
            )

        if "print(json.dumps(env))" in python_cmd:
            return (
                f'{{"version_info": [{version.major}, {version.minor},'
                f" {version.patch}]}}"
            )

        if "sys.version_info[:3]" in python_cmd:
            return version.text

        if "sys.version_info[:2]" in python_cmd:
            return f"{version.major}.{version.minor}"

        if "import sys; print(sys.executable)" in python_cmd:
            executable = cmd[0]
            basename = os.path.basename(executable)
            return f"/usr/bin/{basename}"

        if "print(sys.base_prefix)" in python_cmd:
            return sys.base_prefix

        assert "import sys; print(sys.prefix)" in python_cmd
        return "/prefix"

    return check_output


@pytest.fixture
def in_project_venv_dir(poetry: Poetry) -> Iterator[Path]:
    os.environ.pop("VIRTUAL_ENV", None)
    venv_dir = poetry.file.path.parent.joinpath(".venv")
    venv_dir.mkdir()
    try:
        yield venv_dir
    finally:
        venv_dir.rmdir()


@pytest.mark.parametrize(
    ("section", "version", "expected"),
    [
        ("foo", None, "3.10"),
        ("bar", None, "3.11"),
        ("baz", None, "3.12"),
        ("bar", "3.11", "3.11"),
        ("bar", "3.10", None),
    ],
)
def test_envs_file_remove_section(
    tmp_path: Path, section: str, version: str | None, expected: str | None
) -> None:
    envs_file_path = tmp_path / "envs.toml"

    envs_file = TOMLFile(envs_file_path)
    doc = tomlrt.Document()
    doc["foo"] = {"minor": "3.10", "patch": "3.10.13"}
    doc["bar"] = {"minor": "3.11", "patch": "3.11.7"}
    doc["baz"] = {"minor": "3.12", "patch": "3.12.1"}
    envs_file.write(doc)

    minor = EnvsFile(envs_file_path).remove_section(section, version)

    assert minor == expected

    envs = TOMLFile(envs_file_path).read()
    if expected is None:
        assert section in envs
    else:
        assert section not in envs
    for other_section in {"foo", "bar", "baz"} - {section}:
        assert other_section in envs


def test_activate_in_project_venv_no_explicit_config(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    mocker: MockerFixture,
    venv_name: str,
    in_project_venv_dir: Path,
    mocked_python_register: MockedPythonRegister,
) -> None:
    mocked_python_register("3.7.1")
    m = mocker.patch("poetry.utils.env.EnvManager.build_venv", side_effect=build_venv)

    env = manager.activate("python3.7")

    assert env.path == tmp_path / "poetry-fixture-simple" / ".venv"
    assert env.base == Path(sys.base_prefix)

    m.assert_called_with(
        tmp_path / "poetry-fixture-simple" / ".venv",
        executable=Path("/usr/bin/python3.7"),
        flags={
            "always-copy": False,
            "system-site-packages": False,
            "no-pip": False,
        },
        prompt="simple-project-py3.7",
    )

    envs_file = TOMLFile(tmp_path / "envs.toml")
    assert not envs_file.exists()


def test_activate_activates_non_existing_virtualenv_no_envs_file(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    m = mocker.patch("poetry.utils.env.EnvManager.build_venv", side_effect=build_venv)

    env = manager.activate("python3.7")

    m.assert_called_with(
        tmp_path / f"{venv_name}-py3.7",
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )

    envs_file = TOMLFile(tmp_path / "envs.toml")

    assert envs_file.exists()
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.7"
    assert envs[venv_name]["patch"] == "3.7.1"

    assert env.path == tmp_path / f"{venv_name}-py3.7"
    assert env.base == Path(sys.base_prefix)


def test_activate_fails_when_python_cannot_be_found(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    os.mkdir(tmp_path / f"{venv_name}-py3.7")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("2.7.1")

    with pytest.raises(PythonVersionNotFoundError) as e:
        manager.activate("python3.7")

    expected_message = "Could not find the python executable python3.7"
    assert str(e.value) == expected_message


def test_activate_activates_existing_virtualenv_no_envs_file(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    os.mkdir(tmp_path / f"{venv_name}-py3.7")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch("subprocess.check_output", side_effect=check_output_wrapper())
    m = mocker.patch("poetry.utils.env.EnvManager.build_venv", side_effect=build_venv)

    env = manager.activate("python3.7")

    m.assert_not_called()

    envs_file = TOMLFile(tmp_path / "envs.toml")
    assert envs_file.exists()
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.7"
    assert envs[venv_name]["patch"] == "3.7.1"

    assert env.path == tmp_path / f"{venv_name}-py3.7"
    assert env.base == Path(sys.base_prefix)


def test_activate_activates_same_virtualenv_with_envs_file(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.1"}
    envs_file.write(doc)

    os.mkdir(tmp_path / f"{venv_name}-py3.7")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch("subprocess.check_output", side_effect=check_output_wrapper())
    m = mocker.patch("poetry.utils.env.EnvManager.create_venv")

    env = manager.activate("python3.7")

    m.assert_not_called()

    assert envs_file.exists()
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.7"
    assert envs[venv_name]["patch"] == "3.7.1"

    assert env.path == tmp_path / f"{venv_name}-py3.7"
    assert env.base == Path(sys.base_prefix)


def test_activate_activates_different_virtualenv_with_envs_file(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.1"}
    envs_file.write(doc)

    os.mkdir(tmp_path / f"{venv_name}-py3.7")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.6.6")
    mocked_python_register("3.7.1")

    m = mocker.patch("poetry.utils.env.EnvManager.build_venv", side_effect=build_venv)

    env = manager.activate("python3.6")

    m.assert_called_with(
        tmp_path / f"{venv_name}-py3.6",
        executable=Path("/usr/bin/python3.6"),
        flags=venv_flags_default,
        prompt="simple-project-py3.6",
    )

    assert envs_file.exists()
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.6"
    assert envs[venv_name]["patch"] == "3.6.6"

    assert env.path == tmp_path / f"{venv_name}-py3.6"
    assert env.base == Path(sys.base_prefix)


def test_activate_activates_recreates_for_different_patch(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    os.mkdir(tmp_path / f"{venv_name}-py3.7")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.7")

    build_venv_m.assert_called_with(
        tmp_path / f"{venv_name}-py3.7",
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )
    remove_venv_m.assert_called_with(tmp_path / f"{venv_name}-py3.7")

    assert envs_file.exists()
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.7"
    assert envs[venv_name]["patch"] == "3.7.1"

    assert env.path == tmp_path / f"{venv_name}-py3.7"
    assert env.base == Path(sys.base_prefix)
    assert (tmp_path / f"{venv_name}-py3.7").exists()


@pytest.mark.parametrize("in_venv", [False, True])
def test_activate_keeps_sane_venv_when_envs_toml_patch_is_stale(
    tmp_path: Path,
    manager: EnvManager,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    monkeypatch: pytest.MonkeyPatch,
    in_venv: bool,
) -> None:
    if in_venv:
        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "other-venv"))
    else:
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    venvs_dir = tmp_path / "venvs"
    venvs_dir.mkdir()
    config.merge({"virtualenvs": {"path": str(venvs_dir)}})

    minor = f"{sys.version_info[0]}.{sys.version_info[1]}"
    actual_patch = ".".join(str(v) for v in sys.version_info[:3])
    stale_patch = f"{minor}.{sys.version_info[2] + 1}"

    venv_dir = venvs_dir / f"{venv_name}-py{minor}"
    manager.build_venv(venv_dir, executable=Path(sys.executable))
    created_venv = VirtualEnv(venv_dir)

    envs_file = TOMLFile(venvs_dir / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": minor, "patch": stale_patch}
    envs_file.write(doc)

    create_venv_m = mocker.spy(manager, "create_venv")
    remove_venv_m = mocker.spy(manager, "remove_venv")

    env = manager.activate(str(created_venv.python))

    create_venv_m.assert_not_called()
    remove_venv_m.assert_not_called()
    assert created_venv.python.exists()
    assert env.path == venv_dir
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == minor
    assert envs[venv_name]["patch"] == actual_patch


def test_activate_recreates_sane_venv_when_patch_differs(
    tmp_path: Path,
    manager: EnvManager,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    mocked_python_register: MockedPythonRegister,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    venv_dir = tmp_path / f"{venv_name}-py3.7"
    venv_dir.mkdir()
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch(
        "poetry.utils.env.VirtualEnv.version_info",
        new_callable=mocker.PropertyMock,
        return_value=(3, 7, 0),
    )
    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.7")

    build_venv_m.assert_called_with(
        venv_dir,
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )
    remove_venv_m.assert_called_with(venv_dir)
    assert env.path == venv_dir
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.7"
    assert envs[venv_name]["patch"] == "3.7.1"


def test_activate_rejects_unsupported_python_even_when_sane_venv_matches(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    monkeypatch: pytest.MonkeyPatch,
    mocked_python_register: MockedPythonRegister,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    venv_dir = tmp_path / f"{venv_name}-py3.7"
    venv_dir.mkdir()
    config.merge({"virtualenvs": {"path": str(tmp_path)}})
    poetry.package.python_versions = ">=3.11"

    mocked_python_register("3.7.1")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch(
        "poetry.utils.env.VirtualEnv.marker_env",
        new_callable=mocker.PropertyMock,
        return_value={
            "version_info": (3, 7, 1),
            "platform_python_implementation": "CPython",
            "free_threading": False,
        },
    )

    with pytest.raises(NoCompatiblePythonVersionFoundError):
        manager.activate("python3.7")

    assert envs_file.read()[venv_name] == {"minor": "3.7", "patch": "3.7.0"}


@pytest.mark.parametrize("with_pyvenv_cfg", [False, True])
def test_activate_recreates_broken_venv_when_envs_toml_matches(
    tmp_path: Path,
    manager: EnvManager,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    mocked_python_register: MockedPythonRegister,
    with_pyvenv_cfg: bool,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.1"}
    envs_file.write(doc)

    venv_dir = tmp_path / f"{venv_name}-py3.7"
    venv_dir.mkdir()
    if with_pyvenv_cfg:
        (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.7")

    remove_venv_m.assert_called_with(venv_dir)
    build_venv_m.assert_called_with(
        venv_dir,
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )
    assert env.path == venv_dir


def test_activate_recreates_older_patch_when_switching_minor_in_venv(
    tmp_path: Path,
    manager: EnvManager,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    mocked_python_register: MockedPythonRegister,
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "other-venv"))

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.6", "patch": "3.6.6"}
    envs_file.write(doc)

    venv_dir = tmp_path / f"{venv_name}-py3.7"
    venv_dir.mkdir()
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch(
        "poetry.utils.env.VirtualEnv.marker_env",
        new_callable=mocker.PropertyMock,
        return_value={
            "version_info": (3, 7, 0),
            "platform_python_implementation": "CPython",
            "free_threading": False,
        },
    )
    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.7")

    remove_venv_m.assert_called_with(venv_dir)
    build_venv_m.assert_called_with(
        venv_dir,
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )
    assert env.path == venv_dir
    assert envs_file.read()[venv_name] == {"minor": "3.7", "patch": "3.7.1"}


@pytest.mark.parametrize(
    ("existing_impl", "existing_ft", "requested_impl", "requested_ft"),
    [
        ("CPython", False, "PyPy", False),
        ("CPython", False, "CPython", True),
    ],
)
def test_activate_recreates_when_interpreter_variant_differs(
    tmp_path: Path,
    manager: EnvManager,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    mocked_python_register: MockedPythonRegister,
    existing_impl: str,
    existing_ft: bool,
    requested_impl: str,
    requested_ft: bool,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    venv_dir = tmp_path / f"{venv_name}-py3.7"
    venv_dir.mkdir()
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    requested = mocked_python_register(
        "3.7.1",
        implementation=requested_impl,
        free_threaded=requested_ft,
    )
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch(
        "poetry.utils.env.VirtualEnv.marker_env",
        new_callable=mocker.PropertyMock,
        return_value={
            "version_info": (3, 7, 1),
            "platform_python_implementation": existing_impl,
            "free_threading": existing_ft,
        },
    )
    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.7")

    remove_venv_m.assert_called_with(venv_dir)
    build_venv_m.assert_called_with(
        venv_dir,
        executable=requested.executable,
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )
    assert env.path == venv_dir
    assert envs_file.read()[venv_name] == {"minor": "3.7", "patch": "3.7.1"}


def test_activate_in_project_venv_recreates_when_variant_differs(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_flags_default: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    mocked_python_register: MockedPythonRegister,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    config.merge({"virtualenvs": {"in-project": True}})

    venv_dir = poetry.file.path.parent / ".venv"
    venv_dir.mkdir()

    requested = mocked_python_register("3.7.1", implementation="PyPy")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch(
        "poetry.utils.env.VirtualEnv.marker_env",
        new_callable=mocker.PropertyMock,
        return_value={
            "version_info": (3, 7, 1),
            "platform_python_implementation": "CPython",
            "free_threading": False,
        },
    )
    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.7")

    remove_venv_m.assert_called_with(venv_dir)
    build_venv_m.assert_called_with(
        venv_dir,
        executable=requested.executable,
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )
    assert env.path == venv_dir


def test_activate_does_not_recreate_when_switching_minor(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    os.mkdir(tmp_path / f"{venv_name}-py3.7")
    os.mkdir(tmp_path / f"{venv_name}-py3.6")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocked_python_register("3.7.1")
    mocked_python_register("3.6.6")
    mocker.patch("poetry.utils.env.VirtualEnv.is_sane", return_value=True)
    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    build_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )
    remove_venv_m = mocker.patch(
        "poetry.utils.env.EnvManager.remove_venv", side_effect=EnvManager.remove_venv
    )

    env = manager.activate("python3.6")

    build_venv_m.assert_not_called()
    remove_venv_m.assert_not_called()

    assert envs_file.exists()
    envs = envs_file.read()
    assert envs[venv_name]["minor"] == "3.6"
    assert envs[venv_name]["patch"] == "3.6.6"

    assert env.path == tmp_path / f"{venv_name}-py3.6"
    assert env.base == Path(sys.base_prefix)
    assert (tmp_path / f"{venv_name}-py3.6").exists()


def test_activate_with_in_project_setting_does_not_fail_if_no_venvs_dir(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    tmp_path: Path,
    mocker: MockerFixture,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    config.merge(
        {
            "virtualenvs": {
                "path": str(tmp_path / "virtualenvs"),
                "in-project": True,
            }
        }
    )

    mocked_python_register("3.7.1")
    m = mocker.patch("poetry.utils.env.EnvManager.build_venv")

    manager.activate("python3.7")

    m.assert_called_with(
        poetry.file.path.parent / ".venv",
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )

    envs_file = TOMLFile(tmp_path / "virtualenvs" / "envs.toml")
    assert not envs_file.exists()


def test_activate_with_in_project_setting_if_venv_is_file(
    manager: EnvManager,
    poetry: Poetry,
    io: BufferedIO,
    config: Config,
    tmp_path: Path,
    mocker: MockerFixture,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    config.merge(
        {
            "virtualenvs": {
                "path": str(tmp_path / "virtualenvs"),
                "in-project": True,
            }
        }
    )

    mocked_python_register("3.7.1")
    m = mocker.patch("poetry.utils.env.EnvManager.build_venv")

    venv_path = poetry.file.path.parent / ".venv"
    assert not venv_path.exists()
    venv_path.touch()
    assert venv_path.is_file()

    manager.activate("python3.7")

    m.assert_called_with(
        poetry.file.path.parent / ".venv",
        executable=Path("/usr/bin/python3.7"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )

    envs_file = TOMLFile(tmp_path / "virtualenvs" / "envs.toml")
    assert not envs_file.exists()

    # The .venv file is removed, but no .venv is created because we mocked build_venv.
    assert not venv_path.exists()
    assert (
        f"{venv_path} is not a virtual environment but a file. Removing it."
        in io.fetch_error()
    )


@pytest.mark.parametrize("in_project", [True, False])
def test_activate_recreates_broken_venv(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    mocked_python_register: MockedPythonRegister,
    in_project: bool,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path), "in-project": in_project}})

    if in_project:
        venv = poetry.file.path.parent / ".venv"
    else:
        venv = tmp_path / f"{venv_name}-py3.7"
        # different patch version so that the existing environment is checked
        doc = tomlrt.Document()
        doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
        TOMLFile(tmp_path / "envs.toml").write(doc)
    venv.mkdir()  # no Python executable
    (venv / "old").touch()

    mocked_python_register("3.7.1")
    # Simulate that there is no other Python in PATH.
    mocker.patch("subprocess.check_output", side_effect=FileNotFoundError)
    build_venv_mock = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=build_venv
    )

    env = manager.activate("python3.7")

    assert env.path == venv
    build_venv_mock.assert_called_once()
    assert not (venv / "old").exists()


def test_activate_fails_if_venv_is_broken_and_creation_is_disabled(
    manager: EnvManager,
    config: Config,
    mocker: MockerFixture,
    in_project_venv_dir: Path,
    mocked_python_register: MockedPythonRegister,
) -> None:
    config.merge({"virtualenvs": {"create": False}})
    mocked_python_register("3.7.1")
    # Simulate that there is no other Python in PATH.
    mocker.patch("subprocess.check_output", side_effect=FileNotFoundError)

    with pytest.raises(PoetryConsoleError, match="seems to be broken"):
        manager.activate("python3.7")

    assert in_project_venv_dir.exists()


def test_deactivate_non_activated_but_existing(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    venv_name: str,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    python = ".".join(str(c) for c in sys.version_info[:2])
    (tmp_path / f"{venv_name}-py{python}").mkdir()

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    manager.deactivate()
    env = manager.get()

    assert env.path == tmp_path / f"{venv_name}-py{python}"


def test_deactivate_activated(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    version = Version.from_parts(*sys.version_info[:3])
    other_version = Version.parse("3.4") if version.major == 2 else version.next_minor()
    (tmp_path / f"{venv_name}-py{version.major}.{version.minor}").mkdir()
    (tmp_path / f"{venv_name}-py{other_version.major}.{other_version.minor}").mkdir()

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {
        "minor": f"{other_version.major}.{other_version.minor}",
        "patch": other_version.text,
    }
    envs_file.write(doc)

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(),
    )

    manager.deactivate()
    env = manager.get()

    assert env.path == tmp_path / f"{venv_name}-py{version.major}.{version.minor}"

    envs = envs_file.read()
    assert len(envs) == 0


@pytest.mark.parametrize("in_project", [True, False, None])
def test_get_venv_with_venv_folder_present(
    manager: EnvManager,
    poetry: Poetry,
    in_project_venv_dir: Path,
    in_project: bool | None,
) -> None:
    poetry.config.config["virtualenvs"]["in-project"] = in_project
    venv = manager.get()
    if in_project is False:
        assert venv.path != in_project_venv_dir
    else:
        assert venv.path == in_project_venv_dir


def test_get_prefers_explicitly_activated_virtualenvs_over_env_var(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    os.environ["VIRTUAL_ENV"] = "/environment/prefix"

    config.merge({"virtualenvs": {"path": str(tmp_path)}})
    (tmp_path / f"{venv_name}-py3.7").mkdir()

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(),
    )

    env = manager.get()

    assert env.path == tmp_path / f"{venv_name}-py3.7"
    assert env.base == Path(sys.base_prefix)


@pytest.mark.parametrize(
    "location", ["in-project", "in-project-activated", "activated"]
)
def test_create_venv_fails_if_venv_is_broken_and_creation_is_disabled(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    location: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path), "create": False}})

    if location.startswith("in-project"):
        venv = poetry.file.path.parent / ".venv"
    else:
        venv = tmp_path / "activated"
    if location.endswith("activated"):
        os.environ["VIRTUAL_ENV"] = str(venv)
    venv.mkdir()  # no Python executable

    # Simulate that there is another Python in PATH.
    mocker.patch("subprocess.check_output", side_effect=check_output_wrapper())
    build_venv_mock = mocker.patch("poetry.utils.env.EnvManager.build_venv")

    with pytest.raises(PoetryConsoleError) as e:
        manager.create_venv()

    solution = (
        "Remove the environment (and deactivate it if it is activated)"
        if location.startswith("in-project")
        else "Deactivate the environment"
    )
    assert str(e.value) == (
        f"The virtual environment found in {venv} seems to be broken.\n"
        "Poetry cannot recreate it because virtualenv creation is disabled.\n"
        f"{solution} or set virtualenvs.create to true."
    )
    assert venv.exists()
    build_venv_mock.assert_not_called()


@pytest.mark.parametrize("env_var", ["VIRTUAL_ENV", "CONDA_PREFIX"])
def test_get_ignores_empty_env_prefix(
    manager: EnvManager,
    poetry: Poetry,
    in_project_venv_dir: Path,
    env_var: str,
    mocker: MockerFixture,
) -> None:
    """An empty VIRTUAL_ENV or CONDA_PREFIX should be treated as unset.

    After ``conda deactivate``, conda can leave CONDA_PREFIX set to an
    empty string.  Poetry should not consider that as an active
    virtualenv and should fall back to the in-project .venv instead.

    See: https://github.com/python-poetry/poetry/issues/10770
    """
    os.environ.pop("VIRTUAL_ENV", None)
    os.environ.pop("CONDA_PREFIX", None)
    os.environ[env_var] = ""
    mocker.patch(
        "poetry.utils.env.virtual_env.VirtualEnv.__init__",
        lambda self, *args, **kwargs: setattr(self, "_path", args[0]),
    )
    venv = manager.get()
    assert venv.path == in_project_venv_dir


def test_list(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    venv_name: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    (tmp_path / f"{venv_name}-py3.7").mkdir()
    (tmp_path / f"{venv_name}-py3.6").mkdir()

    venvs = manager.list()

    assert len(venvs) == 2
    assert venvs[0].path == tmp_path / f"{venv_name}-py3.6"
    assert venvs[1].path == tmp_path / f"{venv_name}-py3.7"


def test_remove_by_python_version(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    (tmp_path / f"{venv_name}-py3.7").mkdir()
    (tmp_path / f"{venv_name}-py3.6").mkdir()

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    venv = manager.remove("3.6")

    expected_venv_path = tmp_path / f"{venv_name}-py3.6"
    assert venv.path == expected_venv_path
    assert not expected_venv_path.exists()


def test_remove_by_name(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    (tmp_path / f"{venv_name}-py3.7").mkdir()
    (tmp_path / f"{venv_name}-py3.6").mkdir()

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    venv = manager.remove(f"{venv_name}-py3.6")

    expected_venv_path = tmp_path / f"{venv_name}-py3.6"
    assert venv.path == expected_venv_path
    assert not expected_venv_path.exists()


def test_remove_by_string_with_python_and_version(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    (tmp_path / f"{venv_name}-py3.7").mkdir()
    (tmp_path / f"{venv_name}-py3.6").mkdir()

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    venv = manager.remove("python3.6")

    expected_venv_path = tmp_path / f"{venv_name}-py3.6"
    assert venv.path == expected_venv_path
    assert not expected_venv_path.exists()


def test_remove_by_full_path_to_python(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    (tmp_path / f"{venv_name}-py3.7").mkdir()
    (tmp_path / f"{venv_name}-py3.6").mkdir()

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    expected_venv_path = tmp_path / f"{venv_name}-py3.6"
    python_path = expected_venv_path / "bin" / "python"

    venv = manager.remove(str(python_path))

    assert venv.path == expected_venv_path
    assert not expected_venv_path.exists()


def test_remove_raises_if_acting_on_different_project_by_full_path(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    different_venv_name = "different-project"
    different_venv_path = tmp_path / f"{different_venv_name}-py3.6"
    different_venv_bin_path = different_venv_path / "bin"
    different_venv_bin_path.mkdir(parents=True)

    python_path = different_venv_bin_path / "python"
    python_path.touch(exist_ok=True)

    # Patch initial call where python env path is extracted
    mocker.patch(
        "subprocess.check_output",
        side_effect=lambda *args, **kwargs: str(different_venv_path),
    )

    with pytest.raises(IncorrectEnvError):
        manager.remove(str(python_path))


def test_remove_raises_if_acting_on_different_project_by_name(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    different_venv_name = (
        EnvManager.generate_env_name(
            "different-project",
            str(poetry.file.path.parent),
        )
        + "-py3.6"
    )
    different_venv_path = tmp_path / different_venv_name
    different_venv_bin_path = different_venv_path / "bin"
    different_venv_bin_path.mkdir(parents=True)

    python_path = different_venv_bin_path / "python"
    python_path.touch(exist_ok=True)

    with pytest.raises(IncorrectEnvError):
        manager.remove(different_venv_name)


def test_raises_when_passing_old_env_after_dir_rename(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    venv_name: str,
) -> None:
    # Make sure that poetry raises when trying to remove old venv after you've renamed
    # root directory of the project, which will create another venv with new name.
    # This is not ideal as you still "can't" remove it by name, but it at least doesn't
    # cause any unwanted side effects
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    previous_venv_name = EnvManager.generate_env_name(
        poetry.package.name,
        "previous_dir_name",
    )
    venv_path = tmp_path / f"{venv_name}-py3.6"
    venv_path.mkdir()

    previous_venv_name = f"{previous_venv_name}-py3.6"
    previous_venv_path = tmp_path / previous_venv_name
    previous_venv_path.mkdir()

    with pytest.raises(IncorrectEnvError):
        manager.remove(previous_venv_name)


def test_remove_also_deactivates(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    (tmp_path / f"{venv_name}-py3.7").mkdir()
    (tmp_path / f"{venv_name}-py3.6").mkdir()

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    doc[venv_name] = {"minor": "3.6", "patch": "3.6.6"}
    envs_file.write(doc)

    venv = manager.remove("python3.6")

    expected_venv_path = tmp_path / f"{venv_name}-py3.6"
    assert venv.path == expected_venv_path
    assert not expected_venv_path.exists()

    envs = envs_file.read()
    assert venv_name not in envs


def test_remove_keeps_dir_if_not_deleteable(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
) -> None:
    # Ensure we empty rather than delete folder if its is an active mount point.
    # See https://github.com/python-poetry/poetry/pull/2064
    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    venv_path = tmp_path / f"{venv_name}-py3.6"
    venv_path.mkdir()

    folder1_path = venv_path / "folder1"
    folder1_path.mkdir()

    file1_path = folder1_path / "file1"
    file1_path.touch(exist_ok=False)

    file2_path = venv_path / "file2"
    file2_path.touch(exist_ok=False)

    mocker.patch(
        "subprocess.check_output",
        side_effect=check_output_wrapper(Version.parse("3.6.6")),
    )

    def err_on_rm_venv_only(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.resolve() == venv_path.resolve():
            raise OSError(16, "Test error")  # ERRNO 16: Device or resource busy
        else:
            remove_directory(path)

    m = mocker.patch(
        "poetry.utils.env.env_manager.remove_directory", side_effect=err_on_rm_venv_only
    )

    venv = manager.remove(f"{venv_name}-py3.6")

    m.assert_any_call(venv_path)

    assert venv_path == venv.path
    assert venv_path.exists()

    assert not folder1_path.exists()
    assert not file1_path.exists()
    assert not file2_path.exists()

    m.side_effect = remove_directory  # Avoid teardown using `err_on_rm_venv_only`


def test_create_venv_tries_to_find_a_compatible_python_executable_using_generic_ones_first(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    config_virtualenvs_path: Path,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry.package.python_versions = "^3.6"

    mocked_python_register("2.7.16", make_system=True)
    mocked_python_register("3.7.16", "python3")

    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv()

    m.assert_called_with(
        config_virtualenvs_path / f"{venv_name}-py3.7",
        executable=Path("/usr/bin/python3"),
        flags=venv_flags_default,
        prompt="simple-project-py3.7",
    )


def test_create_venv_finds_no_python_executable(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    config_virtualenvs_path: Path,
    venv_name: str,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry.package.python_versions = "^999"

    with pytest.raises(NoCompatiblePythonVersionFoundError) as e:
        manager.create_venv()

    expected_message = (
        "Poetry was unable to find a compatible version. "
        "If you have one, you can explicitly use it "
        'via the "env use" command.'
    )

    assert str(e.value) == expected_message


def test_create_venv_tries_to_find_a_compatible_python_executable_using_specific_ones(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    config_virtualenvs_path: Path,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry.package.python_versions = "^3.6"

    mocked_python_register("3.5.3")
    mocked_python_register("3.9.0")

    mocker.patch(
        "poetry.utils.env.python.Python.get_system_python",
        return_value=mocked_python_register("2.7.16", make_system=True),
    )
    mocked_python_register("3.5.3")
    mocked_python_register("3.9.0")
    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv()

    m.assert_called_with(
        config_virtualenvs_path / f"{venv_name}-py3.9",
        executable=Path("/usr/bin/python3.9"),
        flags=venv_flags_default,
        prompt="simple-project-py3.9",
    )


def test_create_venv_fails_if_no_compatible_python_version_could_be_found(
    manager: EnvManager, poetry: Poetry, config: Config, mocker: MockerFixture
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry.package.python_versions = "^4.8"

    mocker.patch(
        "subprocess.check_output",
        side_effect=[
            json.dumps(
                {
                    "base_prefix": sys.base_prefix,
                    "marker_env": {},
                    "paths": {},
                }
            ),
            "/usr/bin/python",
            "3.9.0",
        ],
    )
    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    with pytest.raises(NoCompatiblePythonVersionFoundError) as e:
        manager.create_venv()

    expected_message = (
        "Poetry was unable to find a compatible version. "
        "If you have one, you can explicitly use it "
        'via the "env use" command.'
    )

    assert str(e.value) == expected_message
    assert m.call_count == 0


@pytest.mark.parametrize("use_poetry_python", [True, False])
def test_create_venv_does_not_try_to_find_compatible_versions_with_executable(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    mocked_python_register: MockedPythonRegister,
    use_poetry_python: bool,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = use_poetry_python
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry.package.python_versions = "^4.8"

    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    with pytest.raises(NoCompatiblePythonVersionFoundError) as e:
        manager.create_venv(python=mocked_python_register("3.8.0"))

    expected_message = (
        "The specified Python version (3.8.0) is not supported by the project (^4.8).\n"
        "Please choose a compatible version or loosen the python constraint "
        "specified in the pyproject.toml file."
    )

    assert str(e.value) == expected_message
    assert m.call_count == 0


def test_create_venv_uses_patch_version_to_detect_compatibility(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    config_virtualenvs_path: Path,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    version = Version.from_parts(*sys.version_info[:3])
    poetry.package.python_versions = "^" + ".".join(
        str(c) for c in sys.version_info[:3]
    )

    assert version.patch is not None
    python = mocked_python_register(
        f"{version.major}.{version.minor}.{version.patch + 1}"
    )
    mocker.patch(
        "poetry.utils.env.python.Python.get_system_python",
        return_value=python,
    )
    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv()

    m.assert_called_with(
        config_virtualenvs_path / f"{venv_name}-py{version.major}.{version.minor}",
        executable=python.executable,
        flags=venv_flags_default,
        prompt=f"simple-project-py{version.major}.{version.minor}",
    )


def test_create_venv_uses_patch_version_to_detect_compatibility_with_executable(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    config_virtualenvs_path: Path,
    venv_name: str,
    venv_flags_default: dict[str, bool],
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    version = Version.from_parts(*sys.version_info[:3])
    assert version.minor is not None
    poetry.package.python_versions = "~3.6.0"
    venv_name = manager.generate_env_name(
        "simple-project", str(poetry.file.path.parent)
    )

    mocked_python_register("3.6.0")
    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv(python=mocked_python_register("3.6.0"))

    m.assert_called_with(
        config_virtualenvs_path / f"{venv_name}-py3.6",
        executable=Path("/usr/bin/python3.6"),
        flags=venv_flags_default,
        prompt="simple-project-py3.6",
    )


def test_create_venv_fails_if_current_python_version_is_not_supported(
    manager: EnvManager, poetry: Poetry
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    manager.create_venv()

    current_version = Version.parse(".".join(str(c) for c in sys.version_info[:3]))
    assert current_version.minor is not None
    next_version = ".".join(
        str(c) for c in (current_version.major, current_version.minor + 1, 0)
    )
    package_version = "~" + next_version
    poetry.package.python_versions = package_version

    with pytest.raises(InvalidCurrentPythonVersionError) as e:
        manager.create_venv()

    expected_message = (
        f"Current Python version ({current_version}) is not allowed by the project"
        f" ({package_version}).\n"
        f'Please change python executable via the "env use" command.'
    )

    assert str(e.value) == expected_message


@pytest.mark.parametrize("use_poetry_python", [True, False])
def test_create_venv_fails_if_current_python_version_is_not_supported_no_venv_creation(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    use_poetry_python: bool,
) -> None:
    config.config["virtualenvs"]["create"] = False
    config.config["virtualenvs"]["use-poetry-python"] = use_poetry_python
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    current_version = Version.parse(".".join(str(c) for c in sys.version_info[:3]))
    assert current_version.minor is not None
    next_version = ".".join(
        str(c) for c in (current_version.major, current_version.minor + 1, 0)
    )
    package_version = "~" + next_version
    poetry.package.python_versions = package_version

    with pytest.raises(InvalidCurrentPythonVersionError) as e:
        manager.create_venv()

    expected_message = (
        f"Current Python version ({current_version}) is not allowed by the project"
        f" ({package_version}).\n"
        "Poetry cannot switch to a compatible Python version"
        " because virtualenv creation is disabled."
    )

    assert str(e.value) == expected_message


def test_create_venv_project_name_empty_sets_correct_prompt(
    fixture_dir: FixtureDirGetter,
    project_factory: ProjectFactory,
    config: Config,
    mocker: MockerFixture,
    config_virtualenvs_path: Path,
    mocked_python_register: MockedPythonRegister,
) -> None:
    config.config["virtualenvs"]["use-poetry-python"] = True
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry = project_factory("no", source=fixture_dir("no_name_project"))
    manager = EnvManager(poetry)

    poetry.package.python_versions = "^3.7"
    venv_name = manager.generate_env_name(
        "non-package-mode", str(poetry.file.path.parent)
    )

    mocked_python_register("2.7.16", make_system=True)
    mocked_python_register("3.7.1", "python3")

    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv()

    m.assert_called_with(
        config_virtualenvs_path / f"{venv_name}-py3.7",
        executable=Path("/usr/bin/python3"),
        flags={
            "always-copy": False,
            "system-site-packages": False,
            "no-pip": False,
        },
        prompt="non-package-mode-py3.7",
    )


def test_create_venv_accepts_fallback_version_w_nonzero_patchlevel(
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    config_virtualenvs_path: Path,
    venv_name: str,
    mocked_python_register: MockedPythonRegister,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    poetry.package.python_versions = "~3.5.1"

    def mock_check_output(cmd: str, *args: Any, **kwargs: Any) -> str:
        if GET_PYTHON_VERSION_ONELINER in cmd:
            executable = cmd[0]
            if "python3.5" in str(executable):
                return "3.5.12"
            return "3.7.1"

        if GET_ENVIRONMENT_DATA in cmd:
            return json.dumps(
                {
                    "base_prefix": sys.base_prefix,
                    "marker_env": {},
                    "paths": {},
                }
            )

        return "/usr/bin/python3.5"

    mocked_python_register("3.5.12")

    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv()

    m.assert_called_with(
        config_virtualenvs_path / f"{venv_name}-py3.5",
        executable=Path("/usr/bin/python3.5"),
        flags={
            "always-copy": False,
            "system-site-packages": False,
            "no-pip": False,
        },
        prompt="simple-project-py3.5",
    )


@pytest.mark.parametrize("is_inconsistent_entry", [False, True])
def test_create_venv_does_not_keep_inconsistent_envs_entry(
    tmp_path: Path,
    manager: EnvManager,
    poetry: Poetry,
    config: Config,
    mocker: MockerFixture,
    venv_name: str,
    is_inconsistent_entry: bool,
    mocked_python_register: MockedPythonRegister,
    with_no_active_python: MagicMock,
) -> None:
    if "VIRTUAL_ENV" in os.environ:
        del os.environ["VIRTUAL_ENV"]

    # There is an entry in the envs.toml file but the venv does not exist
    envs_file = TOMLFile(tmp_path / "envs.toml")
    doc = tomlrt.Document()
    if is_inconsistent_entry:
        doc[venv_name] = {"minor": "3.7", "patch": "3.7.0"}
    doc["other"] = {"minor": "3.7", "patch": "3.7.0"}
    envs_file.write(doc)

    mocked_python_register("3.7.0")

    config.merge({"virtualenvs": {"path": str(tmp_path)}})

    m = mocker.patch(
        "poetry.utils.env.EnvManager.build_venv", side_effect=lambda *args, **kwargs: ""
    )

    manager.create_venv()

    m.assert_called()

    assert envs_file.exists()
    envs = envs_file.read()
    assert venv_name not in envs
    assert envs["other"]["minor"] == "3.7"
    assert envs["other"]["patch"] == "3.7.0"


def test_build_venv_does_not_change_loglevel(
    tmp_path: Path, manager: EnvManager, caplog: LogCaptureFixture
) -> None:
    # see https://github.com/python-poetry/poetry/pull/8760
    venv_path = tmp_path / "venv"
    caplog.set_level(logging.DEBUG)
    manager.build_venv(venv_path)
    assert logging.root.level == logging.DEBUG


@pytest.mark.skipif(sys.platform != "darwin", reason="requires darwin")
def test_venv_backup_exclusion(tmp_path: Path, manager: EnvManager) -> None:
    import xattr

    venv_path = tmp_path / "Virtual Env"

    manager.build_venv(venv_path)

    value = (
        b"bplist00_\x10\x11com.apple.backupd"
        b"\x08\x00\x00\x00\x00\x00\x00\x01\x01\x00\x00\x00\x00\x00\x00\x00"
        b"\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x1c"
    )
    assert (
        xattr.getxattr(
            str(venv_path), "com.apple.metadata:com_apple_backup_excludeItem"
        )
        == value
    )


def test_generate_env_name_ignores_case_for_case_insensitive_fs(
    poetry: Poetry,
    tmp_path: Path,
) -> None:
    venv_name1 = EnvManager.generate_env_name(poetry.package.name, "MyDiR")
    venv_name2 = EnvManager.generate_env_name(poetry.package.name, "mYdIr")
    if sys.platform == "win32":
        assert venv_name1 == venv_name2
    else:
        assert venv_name1 != venv_name2


def test_generate_env_name_uses_real_path(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("os.path.realpath", return_value="the_real_dir")
    venv_name1 = EnvManager.generate_env_name("simple-project", "the_real_dir")
    venv_name2 = EnvManager.generate_env_name("simple-project", "linked_dir")
    assert venv_name1 == venv_name2


def test_create_venv_invalid_prompt_template_variable(
    manager: EnvManager, poetry: Poetry, config: Config
) -> None:
    config.merge({"virtualenvs": {"prompt": "{project_name}-{invalid_var}"}})

    with pytest.raises(PoetryConsoleError) as exc_info:
        manager.create_venv()

    assert "Invalid template variable 'invalid_var'" in str(exc_info.value)
    assert "Valid variables are: {project_name}, {python_version}" in str(
        exc_info.value
    )


def test_create_venv_malformed_prompt_template(
    manager: EnvManager, poetry: Poetry, config: Config
) -> None:
    config.merge({"virtualenvs": {"prompt": "{project_name"}})  # Missing closing brace

    with pytest.raises(PoetryConsoleError) as exc_info:
        manager.create_venv()

    assert "Invalid template string in 'virtualenvs.prompt' setting" in str(
        exc_info.value
    )
