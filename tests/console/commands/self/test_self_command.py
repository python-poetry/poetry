from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cleo.testers.application_tester import ApplicationTester
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.package import Package
from poetry.core.packages.project_package import ProjectPackage

from poetry.__version__ import __version__
from poetry.console.application import Application
from poetry.console.commands.self.self_command import SelfCommand
from poetry.factory import Factory


if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def example_system_pyproject() -> str:
    package = ProjectPackage("poetry-instance", __version__)
    plugin = Package("poetry-plugin", "1.2.3")

    package.add_dependency(
        Dependency(plugin.name, "^1.2.3", groups=[SelfCommand.ADDITIONAL_PACKAGE_GROUP])
    )
    content = Factory.create_legacy_pyproject_from_package(package)
    return content.render().rstrip("\n")


def test_generate_system_pyproject_trailing_newline(
    example_system_pyproject: str,
) -> None:
    cmd = SelfCommand()
    cmd.system_pyproject.write_text(example_system_pyproject + "\n", encoding="utf-8")
    cmd.generate_system_pyproject()
    generated = cmd.system_pyproject.read_text(encoding="utf-8")

    assert generated.endswith("\n")
    assert not generated.endswith("\n\n")


def test_generate_system_pyproject_carriage_returns(
    example_system_pyproject: str,
) -> None:
    cmd = SelfCommand()
    cmd.system_pyproject.write_text(example_system_pyproject + "\n", encoding="utf-8")
    cmd.generate_system_pyproject()

    with open(
        cmd.system_pyproject, newline="", encoding="utf-8"
    ) as f:  # do not translate newlines
        generated = f.read()

    assert "\r\r" not in generated


@pytest.mark.parametrize("command", ["self install", "self sync"])
def test_self_install_and_sync_run_via_application(
    command: str, mocker: MockerFixture
) -> None:
    """
    Use ApplicationTester because CommandTester does not dispatch the events
    that configure the environment and the installer.
    """
    run = mocker.patch("poetry.installation.installer.Installer.run", return_value=0)

    tester = ApplicationTester(Application())
    tester.execute(command)

    assert tester.io.fetch_error() == ""
    assert tester.status_code == 0
    run.assert_called_once()
