from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from poetry.factory import Factory


if TYPE_CHECKING:
    from cleo.testers.command_tester import CommandTester

    from poetry.config.source import Source
    from poetry.poetry import Poetry
    from tests.types import CommandTesterFactory


@pytest.fixture
def tester(
    command_tester_factory: CommandTesterFactory,
    poetry_with_source: Poetry,
    add_multiple_sources: None,
) -> CommandTester:
    return command_tester_factory("source remove", poetry=poetry_with_source)


@pytest.fixture
def tester_pypi(
    command_tester_factory: CommandTesterFactory,
    poetry_with_pypi: Poetry,
) -> CommandTester:
    return command_tester_factory("source remove", poetry=poetry_with_pypi)


@pytest.fixture
def tester_pypi_and_other(
    command_tester_factory: CommandTesterFactory,
    poetry_with_pypi_and_other: Poetry,
) -> CommandTester:
    return command_tester_factory("source remove", poetry=poetry_with_pypi_and_other)


@pytest.mark.parametrize("modifier", ["lower", "upper"])
def test_source_remove_simple(
    tester: CommandTester,
    poetry_with_source: Poetry,
    source_existing: Source,
    source_one: Source,
    source_two: Source,
    modifier: str,
) -> None:
    tester.execute(getattr(f"{source_existing.name}", modifier)())
    assert (
        tester.io.fetch_output().strip()
        == f"Removing source with name {source_existing.name}."
    )

    poetry_with_source.pyproject.reload()
    sources = poetry_with_source.get_sources()
    assert sources == [source_one, source_two]

    assert tester.status_code == 0


@pytest.mark.parametrize("name", ["pypi", "PyPI"])
def test_source_remove_pypi(
    name: str, tester_pypi: CommandTester, poetry_with_pypi: Poetry
) -> None:
    tester_pypi.execute(name)
    assert tester_pypi.io.fetch_output().strip() == "Removing source with name PyPI."

    poetry_with_pypi.pyproject.reload()
    sources = poetry_with_pypi.get_sources()
    assert sources == []

    assert tester_pypi.status_code == 0


@pytest.mark.parametrize("name", ["pypi", "PyPI"])
def test_source_remove_pypi_and_other(
    name: str,
    tester_pypi_and_other: CommandTester,
    poetry_with_pypi_and_other: Poetry,
    source_existing: Source,
) -> None:
    tester_pypi_and_other.execute(name)
    assert (
        tester_pypi_and_other.io.fetch_output().strip()
        == "Removing source with name PyPI."
    )

    poetry_with_pypi_and_other.pyproject.reload()
    sources = poetry_with_pypi_and_other.get_sources()
    assert sources == [source_existing]

    assert tester_pypi_and_other.status_code == 0


def test_source_remove_rejects_leaving_only_explicit_pypi(
    command_tester_factory: CommandTesterFactory,
    poetry_with_source: Poetry,
    source_existing: Source,
) -> None:
    add = command_tester_factory("source add", poetry=poetry_with_source)
    assert add.execute("--priority=explicit PyPI") == 0
    before = poetry_with_source.file.path.read_bytes()

    remove = command_tester_factory("source remove", poetry=poetry_with_source)
    assert remove.execute(source_existing.name) == 1
    assert remove.io.fetch_error().strip() == (
        f"Cannot remove source {source_existing.name}: "
        "At least one source must not be configured as 'explicit'."
    )
    assert remove.io.fetch_output() == ""
    assert poetry_with_source.file.path.read_bytes() == before


def test_source_remove_restores_implicit_pypi(
    command_tester_factory: CommandTesterFactory,
    poetry_with_source: Poetry,
    source_existing: Source,
    source_explicit: Source,
) -> None:
    add = command_tester_factory("source add", poetry=poetry_with_source)
    add.execute(f"--priority=explicit {source_explicit.name} {source_explicit.url}")
    assert add.status_code == 0

    remove = command_tester_factory("source remove", poetry=poetry_with_source)
    assert remove.execute(source_existing.name) == 0
    poetry_with_source.pyproject.reload()
    assert poetry_with_source.get_sources() == [source_explicit]


@pytest.mark.parametrize("name", ["foo", "pypi", "PyPI"])
def test_source_remove_error(name: str, tester: CommandTester) -> None:
    tester.execute(name)
    assert tester.io.fetch_error().strip() == f"Source with name {name} was not found."
    assert tester.status_code == 1


def test_source_remove_preserves_another_removal(
    command_tester_factory: CommandTesterFactory,
    poetry_with_source: Poetry,
    add_multiple_sources: None,
    source_existing: Source,
    source_one: Source,
    source_two: Source,
) -> None:
    # Both commands have loaded the same project before either writes it.
    other = Factory().create_poetry(poetry_with_source.file.path.parent)
    assert other.get_sources() == [source_existing, source_one, source_two]
    first = command_tester_factory("source remove", poetry=poetry_with_source)
    assert first.execute(source_one.name) == 0

    second = command_tester_factory("source remove", poetry=other)
    assert second.execute(source_existing.name) == 0

    other.pyproject.reload()
    assert other.get_sources() == [source_two]


def test_source_remove_revalidates_after_source_added(
    command_tester_factory: CommandTesterFactory,
    poetry_with_source: Poetry,
    source_existing: Source,
) -> None:
    other = Factory().create_poetry(poetry_with_source.file.path.parent)
    assert other.get_sources() == [source_existing]

    add = command_tester_factory("source add", poetry=poetry_with_source)
    assert add.execute("--priority=explicit PyPI") == 0
    before = other.file.path.read_bytes()

    remove = command_tester_factory("source remove", poetry=other)
    assert remove.execute(source_existing.name) == 1
    assert "Cannot remove source" in remove.io.fetch_error()
    assert other.file.path.read_bytes() == before
