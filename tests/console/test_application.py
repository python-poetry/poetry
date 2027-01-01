from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys

from typing import TYPE_CHECKING
from typing import ClassVar
from typing import cast

import pytest

from cleo.testers.application_tester import ApplicationTester

from poetry.console.application import Application
from poetry.console.commands.command import Command
from poetry.console.commands.installer_command import InstallerCommand
from poetry.plugins.application_plugin import ApplicationPlugin
from poetry.plugins.plugin_manager import ProjectPluginCache
from poetry.repositories.cached_repository import CachedRepository
from poetry.utils.authenticator import Authenticator
from poetry.utils.env import EnvManager
from poetry.utils.env import MockEnv
from poetry.utils.env import NullEnv
from tests.helpers import mock_metadata_entry_points


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cleo.io.inputs.argv_input import ArgvInput
    from pytest_mock import MockerFixture

    from tests.helpers import PoetryTestApplication
    from tests.types import FixtureDirGetter
    from tests.types import SetProjectContext


class FooCommand(Command):
    name = "foo"

    description = "Foo Command"

    def handle(self) -> int:
        self.line("foo called")

        return 0


class AddCommandPlugin(ApplicationPlugin):
    commands: ClassVar[list[type[Command]]] = [FooCommand]


@pytest.fixture
def with_add_command_plugin(mocker: MockerFixture) -> None:
    mock_metadata_entry_points(mocker, AddCommandPlugin)


SUPPRESSIBLE_LOGGER_NAME = "tests.console.some_irrelevant_logger"


class WarnCommand(Command):
    name = "warn"

    description = "A command that has a logger it wants suppressed by default."

    suppressed_loggers: ClassVar[list[str]] = [SUPPRESSIBLE_LOGGER_NAME]

    def handle(self) -> int:
        return 0


class AddWarnCommandPlugin(ApplicationPlugin):
    # FooCommand (defined above) is included here too so a single
    # Application() built from this plugin can run both a command that
    # suppresses SUPPRESSIBLE_LOGGER_NAME and one that doesn't.
    commands: ClassVar[list[type[Command]]] = [WarnCommand, FooCommand]


@pytest.fixture
def with_add_warn_command_plugin(mocker: MockerFixture) -> Iterator[None]:
    mock_metadata_entry_points(mocker, AddWarnCommandPlugin)

    def _reset() -> None:
        # Application._suppressed_logger_levels is a process-global
        # ClassVar (see its own docstring), so a test that leaves
        # SUPPRESSIBLE_LOGGER_NAME suppressed and never runs a second,
        # non-suppressing command would otherwise leak that state into
        # whichever test happens to run next in the same worker process.
        logging.getLogger(SUPPRESSIBLE_LOGGER_NAME).setLevel(logging.NOTSET)
        Application._suppressed_logger_levels.pop(SUPPRESSIBLE_LOGGER_NAME, None)

    _reset()
    yield
    _reset()


@pytest.mark.parametrize(
    ("options", "expected_suppressed"),
    [
        ("", True),
        ("--verbose", False),
        ("-vv", False),
    ],
)
def test_application_suppressed_loggers_are_raised_above_warning(
    with_add_warn_command_plugin: None,
    options: str,
    expected_suppressed: bool,
) -> None:
    """
    A command's suppressed_loggers are raised above WARNING at default
    verbosity, so a warning logged by that logger doesn't reach the user --
    this is what InstallCommand uses to stop poetry-core's group-unaware
    path-dependency warning from firing for a group that isn't part of the
    current install/sync invocation (see issue #10461). Verbose/debug runs
    leave it alone so the full picture is still available on request.
    """

    logger = logging.getLogger(SUPPRESSIBLE_LOGGER_NAME)

    app = Application()
    tester = ApplicationTester(app)
    tester.execute(f"warn {options}".strip())

    assert tester.status_code == 0
    if expected_suppressed:
        assert logger.getEffectiveLevel() > logging.WARNING
    else:
        assert logger.getEffectiveLevel() <= logging.WARNING


def test_application_suppressed_logger_is_restored_to_its_prior_level(
    with_add_warn_command_plugin: None,
) -> None:
    """
    A logger that was suppressed by one command must be restored to the
    level it actually held before poetry touched it, not to whichever level
    a later, non-suppressing command happens to run at -- otherwise a
    logger configured stricter than WARNING by something outside this
    mechanism (an embedding caller, another library, a plugin) gets
    silently lowered the next time an unrelated command runs in the same
    process.
    """

    logger = logging.getLogger(SUPPRESSIBLE_LOGGER_NAME)
    logger.setLevel(logging.CRITICAL)

    app = Application()
    tester = ApplicationTester(app)

    tester.execute("warn")
    assert logger.level == logging.ERROR

    tester.execute("foo")
    assert logger.level == logging.CRITICAL


def test_application_with_plugins(with_add_command_plugin: None) -> None:
    app = Application()

    tester = ApplicationTester(app)
    tester.execute("")

    assert re.search(r"\s+foo\s+Foo Command", tester.io.fetch_output()) is not None
    assert tester.status_code == 0


def test_application_with_plugins_disabled(with_add_command_plugin: None) -> None:
    app = Application()

    tester = ApplicationTester(app)
    tester.execute("--no-plugins")

    assert re.search(r"\s+foo\s+Foo Command", tester.io.fetch_output()) is None
    assert tester.status_code == 0


def test_application_execute_plugin_command(with_add_command_plugin: None) -> None:
    app = Application()

    tester = ApplicationTester(app)
    tester.execute("foo")

    assert tester.io.fetch_output() == "foo called\n"
    assert tester.status_code == 0


def test_application_execute_plugin_command_with_plugins_disabled(
    with_add_command_plugin: None,
) -> None:
    app = Application()

    tester = ApplicationTester(app)
    tester.execute("foo --no-plugins")

    assert tester.io.fetch_output() == ""
    assert "The requested command foo does not exist." in tester.io.fetch_error()
    assert tester.status_code == 1


@pytest.mark.parametrize("with_project_plugins", [False, True])
@pytest.mark.parametrize("no_plugins", [False, True])
def test_application_project_plugins(
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
    no_plugins: bool,
    with_project_plugins: bool,
    mocker: MockerFixture,
    set_project_context: SetProjectContext,
) -> None:
    env = MockEnv(
        path=tmp_path / "env", version_info=(3, 8, 0), sys_path=[str(tmp_path / "env")]
    )
    mocker.patch.object(EnvManager, "get_system_env", return_value=env)

    orig_dir = fixture_dir("project_plugins")
    project_path = tmp_path / "project"
    project_path.mkdir()
    shutil.copy(orig_dir / "pyproject.toml", project_path / "pyproject.toml")
    project_plugin_path = project_path / ProjectPluginCache.PATH
    if with_project_plugins:
        project_plugin_path.mkdir(parents=True)

    with set_project_context(project_path, in_place=True):
        app = Application()

        tester = ApplicationTester(app)
        tester.execute("--no-plugins" if no_plugins else "")

    assert tester.status_code == 0
    sys_path = EnvManager.get_system_env(naive=True).sys_path
    if with_project_plugins and not no_plugins:
        assert sys_path[0] == str(project_plugin_path)
    else:
        assert sys_path[0] != str(project_plugin_path)


@pytest.mark.parametrize("command", ["install", "sync"])
def test_application_only_plugins_does_not_set_up_project_env(
    command: str, mocker: MockerFixture, set_project_context: SetProjectContext
) -> None:
    create_venv = mocker.patch.object(EnvManager, "create_venv")
    ensure_project_plugins = mocker.patch(
        "poetry.plugins.plugin_manager.PluginManager.ensure_project_plugins"
    )

    with set_project_context("sample_project"):
        app = Application()
        tester = ApplicationTester(app)
        tester.execute(f"{command} --only-plugins")

    assert tester.status_code == 0
    ensure_project_plugins.assert_called_once()
    # Only project plugins are installed, so the project's environment
    # is neither created nor needed.
    create_venv.assert_not_called()
    # Placeholders are set for plugins that access the env or the installer.
    installer_command = app.find(command)
    assert isinstance(installer_command, InstallerCommand)
    assert isinstance(installer_command.env, NullEnv)
    assert installer_command.installer.is_dry_run()
    assert installer_command.installer.executor._dry_run


@pytest.mark.parametrize("disable_cache", [True, False])
def test_application_verify_source_cache_flag(
    disable_cache: bool, set_project_context: SetProjectContext
) -> None:
    with set_project_context("sample_project"):
        app = Application()

        tester = ApplicationTester(app)
        command = "debug info"

        if disable_cache:
            command = f"{command} --no-cache"

        assert not app._poetry

        tester.execute(command)

        assert app.poetry.pool.repositories

        for repo in app.poetry.pool.repositories:
            assert isinstance(repo, CachedRepository)
            assert repo._disable_cache == disable_cache


@pytest.mark.parametrize("disable_cache", [True, False])
def test_application_verify_cache_flag_at_install(
    mocker: MockerFixture,
    disable_cache: bool,
    set_project_context: SetProjectContext,
) -> None:
    import poetry.utils.authenticator

    # Set default authenticator to None so that it is recreated for each test
    # and we get a consistent call_count.
    poetry.utils.authenticator._authenticator = None

    with set_project_context("sample_project"):
        app = Application()

        tester = ApplicationTester(app)
        command = "install --dry-run"

        if disable_cache:
            command = f"{command} --no-cache"

        spy = mocker.spy(Authenticator, "__init__")

        tester.execute(command)

        # The third call is the default authenticator, which ignores the cache flag.
        assert spy.call_count == 3
        for call in spy.mock_calls[:2]:
            (_name, _args, kwargs) = call
            assert "disable_cache" in kwargs
            assert disable_cache is kwargs["disable_cache"]


@pytest.mark.parametrize(
    ("tokens", "result"),
    [
        (
            ["-C", "/path/working/dir", "env", "list"],
            ["--directory", "/path/working/dir", "env", "list"],
        ),
        (
            ["-P", "/path/project/dir", "env", "list"],
            ["--project", "/path/project/dir", "env", "list"],
        ),
        (
            ["-P/path/project/dir", "env", "list"],
            ["--project", "/path/project/dir", "env", "list"],
        ),
        (
            ["-v", "run", "-P/path/project/dir", "echo", "--help"],
            [
                "--verbose",
                "--project",
                "/path/project/dir",
                "run",
                "--",
                "echo",
                "--help",
            ],
        ),
        (
            ["--no-ansi", "run", "-V", "python", "-V"],
            ["--version", "--no-ansi", "run", "--", "python", "-V"],
        ),
        (
            ["--no-ansi", "run", "-V", "--", "python", "-V"],
            ["--version", "--no-ansi", "run", "--", "python", "-V"],
        ),
    ],
)
def test_application_input_configuration_and_sorting(
    tokens: list[str], result: list[str], app: PoetryTestApplication
) -> None:
    app.create_io()
    assert app._io is not None

    io_input = cast("ArgvInput", app._io.input)
    io_input._tokens = tokens

    app._configure_io(app._io)
    app._sort_global_options(app._io)

    io_input = cast("ArgvInput", app._io.input)
    assert io_input._tokens == result


def test_no_slow_imports_when_importing_the_cli_entrypoint() -> None:
    """
    This test checks that modules that are slow to import
    (and not required for all commands) are not imported
    when importing the CLI entrypoint.
    """
    code = (
        "import sys, json;"
        "import poetry.console.application;"
        "print(json.dumps(sorted(sys.modules)))"
    )
    loaded_modules = json.loads(
        subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
    )
    assert "requests" not in loaded_modules
    assert "urllib3" not in loaded_modules
