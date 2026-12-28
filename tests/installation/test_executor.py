from __future__ import annotations

import csv
import json
import re
import shutil
import tempfile

from pathlib import Path
from subprocess import CalledProcessError
from typing import TYPE_CHECKING
from typing import Any

import pytest

from build import BuildBackendException
from build import ProjectBuilder
from cleo.formatters.style import Style
from cleo.io.buffered_io import BufferedIO
from cleo.io.outputs.output import Verbosity
from packaging.utils import canonicalize_name
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.package import Package
from poetry.core.packages.utils.link import Link
from poetry.core.packages.utils.utils import path_to_url

from poetry.factory import Factory
from poetry.installation.chef import Chef as BaseChef
from poetry.installation.executor import Executor
from poetry.installation.operations import Install
from poetry.installation.operations import Uninstall
from poetry.installation.operations import Update
from poetry.installation.wheel_installer import WheelInstaller
from poetry.repositories.repository_pool import RepositoryPool
from poetry.utils.cache import ArtifactCache
from poetry.utils.env import MockEnv
from poetry.vcs.git.backend import Git


if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from collections.abc import Mapping
    from collections.abc import Sequence

    from poetry.core.packages.package import PackageFile
    from pytest_mock import MockerFixture

    from poetry.config.config import Config
    from poetry.installation.operations.operation import Operation
    from poetry.repositories.pypi_repository import PyPiRepository
    from poetry.utils.env import VirtualEnv
    from tests.types import FixtureDirGetter


class Chef(BaseChef):
    _directory_wheels: list[Path] | None = None
    _sdist_wheels: list[Path] | None = None
    _use_sdist = False

    def set_directory_wheel(self, wheels: Path | list[Path]) -> None:
        if not isinstance(wheels, list):
            wheels = [wheels]

        self._directory_wheels = wheels

    def set_sdist_wheel(self, wheels: Path | list[Path]) -> None:
        if not isinstance(wheels, list):
            wheels = [wheels]

        self._sdist_wheels = wheels

    def _prepare_sdist(
        self,
        archive: Path,
        destination: Path | None = None,
        config_settings: Mapping[str, str | Sequence[str]] | None = None,
        build_constraints: list[Dependency] | None = None,
    ) -> Path:
        if self._sdist_wheels is not None:
            self._use_sdist = True

        return super()._prepare_sdist(
            archive,
            destination,
            config_settings=config_settings,
            build_constraints=build_constraints,
        )

    def _prepare(
        self,
        directory: Path,
        destination: Path,
        *,
        editable: bool = False,
        config_settings: Mapping[str, str | Sequence[str]] | None = None,
        build_constraints: list[Dependency] | None = None,
    ) -> Path:
        if self._use_sdist and self._sdist_wheels is not None:
            self._use_sdist = False
            wheel = self._sdist_wheels.pop(0)
            self._sdist_wheels.append(wheel)

            return wheel

        if self._directory_wheels is not None:
            wheel = self._directory_wheels.pop(0)
            self._directory_wheels.append(wheel)

            destination.mkdir(parents=True, exist_ok=True)
            dst_wheel = destination / wheel.name
            shutil.copyfile(wheel, dst_wheel)
            return dst_wheel

        return super()._prepare(
            directory,
            destination,
            editable=editable,
            config_settings=config_settings,
            build_constraints=build_constraints,
        )


@pytest.fixture
def env(tmp_path: Path) -> MockEnv:
    path = tmp_path / ".venv"
    path.mkdir(parents=True)

    return MockEnv(path=path, is_venv=True)


@pytest.fixture
def io() -> BufferedIO:
    io = BufferedIO()
    io.output.formatter.set_style("c1_dark", Style("cyan", options=["dark"]))
    io.output.formatter.set_style("c2_dark", Style("default", options=["bold", "dark"]))
    io.output.formatter.set_style("success_dark", Style("green", options=["dark"]))
    io.output.formatter.set_style("warning", Style("yellow"))

    return io


@pytest.fixture
def io_decorated() -> BufferedIO:
    io = BufferedIO(decorated=True)
    io.output.formatter.set_style("c1", Style("cyan"))
    io.output.formatter.set_style("success", Style("green"))

    return io


@pytest.fixture
def io_not_decorated() -> BufferedIO:
    io = BufferedIO(decorated=False)

    return io


@pytest.fixture
def pool(pypi_repository: PyPiRepository) -> RepositoryPool:
    pool = RepositoryPool()

    pypi_repository._fallback = True
    pool.add_repository(pypi_repository)

    return pool


@pytest.fixture
def executor(
    env: MockEnv, pool: RepositoryPool, config: Config, io: BufferedIO
) -> Executor:
    return Executor(env, pool, config, io)


@pytest.fixture
def copy_wheel(tmp_path: Path, fixture_dir: FixtureDirGetter) -> Callable[[], Path]:
    def _copy_wheel() -> Path:
        tmp_name = tempfile.mktemp()
        (tmp_path / tmp_name).mkdir()

        shutil.copyfile(
            fixture_dir("distributions") / "demo-0.1.2-py2.py3-none-any.whl",
            tmp_path / tmp_name / "demo-0.1.2-py2.py3-none-any.whl",
        )
        return tmp_path / tmp_name / "demo-0.1.2-py2.py3-none-any.whl"

    return _copy_wheel


@pytest.fixture
def wheel(copy_wheel: Callable[[], Path]) -> Iterator[Path]:
    archive = copy_wheel()

    yield archive

    if archive.exists():
        archive.unlink()


def test_execute_executes_a_batch_of_operations(
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
    copy_wheel: Callable[[], Path],
    fixture_dir: FixtureDirGetter,
) -> None:
    wheel_install = mocker.patch.object(WheelInstaller, "install")

    config.merge({"cache-dir": str(tmp_path)})
    artifact_cache = ArtifactCache(cache_dir=config.artifacts_cache_directory)

    prepare_spy = mocker.spy(Chef, "_prepare")
    chef = Chef(artifact_cache, env, Factory.create_pool(config))
    chef.set_directory_wheel([copy_wheel(), copy_wheel()])
    chef.set_sdist_wheel(copy_wheel())

    io.set_verbosity(Verbosity.VERY_VERBOSE)

    executor = Executor(env, pool, config, io)
    executor._chef = chef

    file_package = Package(
        "demo",
        "0.1.0",
        source_type="file",
        source_url=(fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl")
        .resolve()
        .as_posix(),
    )

    directory_package = Package(
        "simple-project",
        "1.2.3",
        source_type="directory",
        source_url=fixture_dir("simple_project").resolve().as_posix(),
    )

    git_package = Package(
        "demo",
        "0.1.0",
        source_type="git",
        source_reference="master",
        source_url="https://github.com/demo/demo.git",
        develop=True,
    )

    return_code = executor.execute(
        [
            Install(Package("pytest", "3.5.1")),
            Uninstall(Package("attrs", "17.4.0")),
            Update(Package("requests", "2.18.3"), Package("requests", "2.18.4")),
            Update(Package("pytest", "3.5.1"), Package("pytest", "3.5.0")),
            Uninstall(Package("clikit", "0.2.3")).skip("Not currently installed"),
            Install(file_package),
            Install(directory_package),
            Install(git_package),
        ]
    )

    expected = f"""
Package operations: 4 installs, 2 updates, 1 removal

  - Installing pytest (3.5.1)
  - Removing attrs (17.4.0)
  - Updating requests (2.18.3 -> 2.18.4)
  - Downgrading pytest (3.5.1 -> 3.5.0)
  - Installing demo (0.1.0 {file_package.source_url})
  - Installing simple-project (1.2.3 {directory_package.source_url})
  - Installing demo (0.1.0 master)
"""

    expected_lines = set(expected.splitlines())
    output_lines = set(io.fetch_output().splitlines())
    assert output_lines == expected_lines
    assert wheel_install.call_count == 6
    # 3 pip uninstalls: one for the remove operation and two for the update operations
    assert len(env.executed) == 3
    assert return_code == 0

    assert prepare_spy.call_count == 2
    assert {
        args.args[1].name.split("-")[0]: args.kwargs.get("editable")
        for args in prepare_spy.call_args_list
    } == {"simple_project": False, "demo": True}


@pytest.mark.parametrize("source_type", ["git", "file", "url"])
def test_execute_build_config_settings_passed(
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
    copy_wheel: Callable[[], Path],
    fixture_dir: FixtureDirGetter,
    source_type: str,
) -> None:
    wheel_install = mocker.patch.object(WheelInstaller, "install")

    config_settings_demo = {"CC": "gcc", "--build-option": ["--one", "--two"]}

    config.merge(
        {
            "cache-dir": str(tmp_path),
            "installer": {"build-config-settings": {"demo": config_settings_demo}},
        }
    )
    artifact_cache = ArtifactCache(cache_dir=config.artifacts_cache_directory)

    prepare_spy = mocker.spy(Chef, "_prepare")
    chef = Chef(artifact_cache, env, Factory.create_pool(config))
    chef.set_directory_wheel([copy_wheel(), copy_wheel()])
    chef.set_sdist_wheel(copy_wheel())

    executor = Executor(env, pool, config, io)
    executor._chef = chef

    directory_package = Package(
        "simple-project",
        "1.2.3",
        source_type="directory",
        source_url=fixture_dir("simple_project").resolve().as_posix(),
    )

    if source_type == "git":
        ref = "master"
        demo_package = Package(
            "demo",
            "0.1.0",
            source_type="git",
            source_reference=ref,
            source_url="https://github.com/demo/demo.git",
        )
        version_info = ref
    elif source_type == "file":
        url = (fixture_dir("distributions") / "demo-0.1.0.tar.gz").resolve().as_posix()
        demo_package = Package("demo", "0.1.0", source_type="file", source_url=url)
        version_info = url
    elif source_type == "url":
        url = "https://files.pythonhosted.org/demo-0.1.0.tar.gz"
        demo_package = Package("demo", "0.1.0", source_type="url", source_url=url)
        version_info = url
    else:
        raise ValueError

    return_code = executor.execute(
        [
            Install(directory_package),
            Install(demo_package),
        ]
    )

    expected = f"""
Package operations: 2 installs, 0 updates, 0 removals

  - Installing simple-project (1.2.3 {directory_package.source_url})
  - Installing demo (0.1.0 {version_info})
"""

    expected_lines = set(expected.splitlines())
    output_lines = set(io.fetch_output().splitlines())
    assert output_lines == expected_lines
    assert wheel_install.call_count == 2
    assert return_code == 0

    assert prepare_spy.call_count == 2
    assert {
        args.args[1].name.split("-")[0]: args.kwargs.get("config_settings")
        for args in prepare_spy.call_args_list
    } == {"simple_project": None, "demo": config_settings_demo}


@pytest.mark.parametrize("source_type", ["git", "file"])
def test_execute_build_constraints_passed(
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
    copy_wheel: Callable[[], Path],
    fixture_dir: FixtureDirGetter,
    source_type: str,
) -> None:
    wheel_install = mocker.patch.object(WheelInstaller, "install")

    artifact_cache = ArtifactCache(cache_dir=config.artifacts_cache_directory)

    prepare_spy = mocker.spy(Chef, "_prepare")
    chef = Chef(artifact_cache, env, Factory.create_pool(config))
    chef.set_directory_wheel([copy_wheel(), copy_wheel()])
    chef.set_sdist_wheel(copy_wheel())

    build_constraints_demo = [Dependency("setuptools", "<75")]
    build_constraints = {canonicalize_name("demo"): build_constraints_demo}
    executor = Executor(env, pool, config, io, build_constraints=build_constraints)
    executor._chef = chef

    directory_package = Package(
        "simple-project",
        "1.2.3",
        source_type="directory",
        source_url=fixture_dir("simple_project").resolve().as_posix(),
    )

    if source_type == "git":
        ref = "master"
        demo_package = Package(
            "demo",
            "0.1.0",
            source_type="git",
            source_reference=ref,
            source_url="https://github.com/demo/demo.git",
        )
        version_info = ref
    elif source_type == "file":
        url = (fixture_dir("distributions") / "demo-0.1.0.tar.gz").resolve().as_posix()
        demo_package = Package("demo", "0.1.0", source_type="file", source_url=url)
        version_info = url
    elif source_type == "url":
        url = "https://files.pythonhosted.org/demo-0.1.0.tar.gz"
        demo_package = Package("demo", "0.1.0", source_type="url", source_url=url)
        version_info = url
    else:
        raise ValueError

    return_code = executor.execute(
        [
            Install(directory_package),
            Install(demo_package),
        ]
    )

    expected = f"""
Package operations: 2 installs, 0 updates, 0 removals

  - Installing simple-project (1.2.3 {directory_package.source_url})
  - Installing demo (0.1.0 {version_info})
"""

    expected_lines = set(expected.splitlines())
    output_lines = set(io.fetch_output().splitlines())
    assert output_lines == expected_lines
    assert wheel_install.call_count == 2
    assert return_code == 0

    assert prepare_spy.call_count == 2
    assert {
        args.args[1].name.split("-")[0]: args.kwargs.get("build_constraints")
        for args in prepare_spy.call_args_list
    } == {"simple_project": None, "demo": build_constraints_demo}


@pytest.mark.parametrize(
    "operations, has_warning",
    [
        (
            [Install(Package("black", "21.11b0")), Install(Package("pytest", "3.5.1"))],
            True,
        ),
        (
            [
                Uninstall(Package("black", "21.11b0")),
                Uninstall(Package("pytest", "3.5.1")),
            ],
            False,
        ),
        (
            [
                Update(Package("black", "19.10b0"), Package("black", "21.11b0")),
                Update(Package("pytest", "3.5.0"), Package("pytest", "3.5.1")),
            ],
            True,
        ),
    ],
)
def test_execute_prints_warning_for_yanked_package(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
    operations: list[Operation],
    has_warning: bool,
) -> None:
    config.merge({"cache-dir": str(tmp_path)})

    executor = Executor(env, pool, config, io)

    return_code = executor.execute(operations)

    expected = (
        "Warning: The file chosen for install of black 21.11b0 "
        "(black-21.11b0-py3-none-any.whl) is yanked. Reason for being yanked: "
        "Broken regex dependency. Use 21.11b1 instead."
    )
    output = io.fetch_output()
    error = io.fetch_error()
    assert return_code == 0, f"\noutput: {output}\nerror: {error}\n"
    assert "pytest" not in error
    if has_warning:
        assert expected in error
        assert error.count("is yanked") == 1
    else:
        assert expected not in error
        assert error.count("yanked") == 0


@pytest.mark.skip(reason="https://github.com/python-poetry/poetry/issues/7983")
def test_execute_prints_warning_for_invalid_wheels(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
) -> None:
    config.merge({"cache-dir": str(tmp_path)})

    executor = Executor(env, pool, config, io)

    base_url = "https://files.pythonhosted.org/"
    wheel1 = "demo_invalid_record-0.1.0-py2.py3-none-any.whl"
    wheel2 = "demo_invalid_record2-0.1.0-py2.py3-none-any.whl"
    return_code = executor.execute(
        [
            Install(
                Package(
                    "demo-invalid-record",
                    "0.1.0",
                    source_type="url",
                    source_url=f"{base_url}/{wheel1}",
                )
            ),
            Install(
                Package(
                    "demo-invalid-record2",
                    "0.1.0",
                    source_type="url",
                    source_url=f"{base_url}/{wheel2}",
                )
            ),
        ]
    )

    warning1 = f"""\
<warning>Warning: Validation of the RECORD file of {wheel1} failed.\
 Please report to the maintainers of that package so they can fix their build process.\
 Details:
In .*?{wheel1}, demo/__init__.py is not mentioned in RECORD
In .*?{wheel1}, demo_invalid_record-0.1.0.dist-info/WHEEL is not mentioned in RECORD
"""

    warning2 = f"""\
<warning>Warning: Validation of the RECORD file of {wheel2} failed.\
 Please report to the maintainers of that package so they can fix their build process.\
 Details:
In .*?{wheel2}, hash / size of demo_invalid_record2-0.1.0.dist-info/METADATA didn't\
 match RECORD
"""

    output = io.fetch_output()
    error = io.fetch_error()
    assert return_code == 0, f"\noutput: {output}\nerror: {error}\n"
    assert re.match(f"{warning1}\n{warning2}", error) or re.match(
        f"{warning2}\n{warning1}", error
    ), error


def test_execute_shows_skipped_operations_if_verbose(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    config_cache_dir: Path,
    env: MockEnv,
) -> None:
    config.merge({"cache-dir": config_cache_dir.as_posix()})

    executor = Executor(env, pool, config, io)
    executor.verbose()

    assert (
        executor.execute(
            [Uninstall(Package("clikit", "0.2.3")).skip("Not currently installed")]
        )
        == 0
    )

    expected = """
Package operations: 0 installs, 0 updates, 0 removals, 1 skipped

  - Removing clikit (0.2.3): Skipped for the following reason: Not currently installed
"""
    assert io.fetch_output() == expected
    assert len(env.executed) == 0


def test_execute_should_show_errors(
    config: Config,
    pool: RepositoryPool,
    mocker: MockerFixture,
    io: BufferedIO,
    env: MockEnv,
) -> None:
    executor = Executor(env, pool, config, io)
    executor.verbose()

    mocker.patch.object(executor, "_install", side_effect=Exception("It failed!"))

    assert executor.execute([Install(Package("clikit", "0.2.3"))]) == 1

    expected = """
Package operations: 1 install, 0 updates, 0 removals

  - Installing clikit (0.2.3)

  Exception

  It failed!
"""

    assert expected in io.fetch_output()


def test_execute_works_with_ansi_output(
    config: Config,
    pool: RepositoryPool,
    io_decorated: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
) -> None:
    config.merge({"cache-dir": str(tmp_path)})

    executor = Executor(env, pool, config, io_decorated)

    return_code = executor.execute(
        [
            Install(Package("cleo", "1.0.0a5")),
        ]
    )

    # fmt: off
    expected = [
        "\x1b[39;1mPackage operations\x1b[39;22m: \x1b[34m1\x1b[39m install, \x1b[34m0\x1b[39m updates, \x1b[34m0\x1b[39m removals",
        "\x1b[34;1m-\x1b[39;22m \x1b[39mInstalling \x1b[39m\x1b[36mcleo\x1b[39m\x1b[39m (\x1b[39m\x1b[39;1m1.0.0a5\x1b[39;22m\x1b[39m)\x1b[39m: \x1b[34mPending...\x1b[39m",
        "\x1b[34;1m-\x1b[39;22m \x1b[39mInstalling \x1b[39m\x1b[36mcleo\x1b[39m\x1b[39m (\x1b[39m\x1b[39;1m1.0.0a5\x1b[39;22m\x1b[39m)\x1b[39m: \x1b[34mDownloading...\x1b[39m",
        "\x1b[34;1m-\x1b[39;22m \x1b[39mInstalling \x1b[39m\x1b[36mcleo\x1b[39m\x1b[39m (\x1b[39m\x1b[39;1m1.0.0a5\x1b[39;22m\x1b[39m)\x1b[39m: \x1b[34mInstalling...\x1b[39m",
        "\x1b[32;1m-\x1b[39;22m \x1b[39mInstalling \x1b[39m\x1b[36mcleo\x1b[39m\x1b[39m (\x1b[39m\x1b[32m1.0.0a5\x1b[39m\x1b[39m)\x1b[39m",  # finished
    ]
    # fmt: on

    output = io_decorated.fetch_output()
    # hint: use print(repr(output)) if you need to debug this

    for line in expected:
        assert line in output
    assert return_code == 0


def test_execute_works_with_no_ansi_output(
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io_not_decorated: BufferedIO,
    tmp_path: Path,
    env: MockEnv,
) -> None:
    config.merge({"cache-dir": str(tmp_path)})

    executor = Executor(env, pool, config, io_not_decorated)

    return_code = executor.execute(
        [
            Install(Package("cleo", "1.0.0a5")),
        ]
    )

    expected = """
Package operations: 1 install, 0 updates, 0 removals

  - Installing cleo (1.0.0a5)
"""
    expected_lines = set(expected.splitlines())
    output_lines = set(io_not_decorated.fetch_output().splitlines())
    assert output_lines == expected_lines
    assert return_code == 0


def test_execute_should_show_operation_as_cancelled_on_subprocess_keyboard_interrupt(
    config: Config,
    pool: RepositoryPool,
    mocker: MockerFixture,
    io: BufferedIO,
    env: MockEnv,
) -> None:
    executor = Executor(env, pool, config, io)
    executor.verbose()

    # A return code of -2 means KeyboardInterrupt in the pip subprocess
    mocker.patch.object(executor, "_install", return_value=-2)

    assert executor.execute([Install(Package("clikit", "0.2.3"))]) == 1

    expected = """
Package operations: 1 install, 0 updates, 0 removals

  - Installing clikit (0.2.3)
  - Installing clikit (0.2.3): Cancelled
"""

    assert io.fetch_output() == expected


def test_execute_should_gracefully_handle_io_error(
    config: Config,
    pool: RepositoryPool,
    mocker: MockerFixture,
    io: BufferedIO,
    env: MockEnv,
) -> None:
    executor = Executor(env, pool, config, io)
    executor.verbose()

    original_write_line = executor._io.write_line

    def write_line(string: str, **kwargs: Any) -> None:
        # Simulate UnicodeEncodeError
        string = string.replace("-", "•")
        string.encode("ascii")
        original_write_line(string, **kwargs)

    mocker.patch.object(io, "write_line", side_effect=write_line)

    assert executor.execute([Install(Package("clikit", "0.2.3"))]) == 1

    expected = r"""
Package operations: 1 install, 0 updates, 0 removals


\s*Unicode\w+Error
"""

    assert re.match(expected, io.fetch_output())


def test_executor_should_delete_incomplete_downloads(
    config: Config,
    io: BufferedIO,
    tmp_path: Path,
    mocker: MockerFixture,
    pool: RepositoryPool,
    env: MockEnv,
) -> None:
    cached_archive = tmp_path / "tomlkit-0.5.3-py2.py3-none-any.whl"

    def download_fail(*_: Any) -> None:
        cached_archive.touch()  # broken archive
        raise Exception("Download error")  # noqa: TRY002

    mocker.patch(
        "poetry.installation.executor.Executor._download_archive",
        side_effect=download_fail,
    )
    mocker.patch(
        "poetry.utils.cache.ArtifactCache._get_cached_archive",
        return_value=None,
    )
    mocker.patch(
        "poetry.utils.cache.ArtifactCache.get_cache_directory_for_link",
        return_value=tmp_path,
    )

    config.merge({"cache-dir": str(tmp_path)})

    executor = Executor(env, pool, config, io)

    with pytest.raises(Exception, match="Download error"):
        executor._download(Install(Package("tomlkit", "0.5.3")))

    assert not cached_archive.exists()


def verify_installed_distribution(
    venv: VirtualEnv, package: Package, url_reference: dict[str, Any] | None = None
) -> None:
    distributions = list(venv.site_packages.distributions(name=package.name))
    assert len(distributions) == 1

    distribution = distributions[0]
    metadata = distribution.metadata
    assert metadata
    assert metadata["Name"] == package.name
    assert metadata["Version"] == package.version.text

    direct_url_file = distribution._path.joinpath(  # type: ignore[attr-defined]
        "direct_url.json"
    )

    if url_reference is not None:
        record_file = distribution._path.joinpath(  # type: ignore[attr-defined]
            "RECORD"
        )
        with open(record_file, encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            rows = list(reader)
        assert all(len(row) == 3 for row in rows)
        record_entries = {row[0] for row in rows}
        direct_url_entry = direct_url_file.relative_to(record_file.parent.parent)
        assert direct_url_file.exists()
        assert str(direct_url_entry) in record_entries
        assert json.loads(direct_url_file.read_text(encoding="utf-8")) == url_reference
    else:
        assert not direct_url_file.exists()


@pytest.mark.parametrize(
    "package",
    [
        Package("demo", "0.1.0"),  # PyPI
        Package(  # private source
            "demo",
            "0.1.0",
            source_type="legacy",
            source_url="http://localhost:3141/root/pypi/+simple",
            source_reference="private",
        ),
    ],
)
def test_executor_should_not_write_pep610_url_references_for_cached_package(
    package: Package,
    mocker: MockerFixture,
    fixture_dir: FixtureDirGetter,
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
) -> None:
    link_cached = fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl"
    package.files = [
        {
            "file": "demo-0.1.0-py2.py3-none-any.whl",
            "hash": (
                "sha256:70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a"
            ),
        }
    ]

    mocker.patch(
        "poetry.installation.executor.Executor._download", return_value=link_cached
    )

    executor = Executor(tmp_venv, pool, config, io)
    executor.execute([Install(package)])
    verify_installed_distribution(tmp_venv, package)
    assert link_cached.exists(), "cached file should not be deleted"


def test_executor_should_write_pep610_url_references_for_wheel_files(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    fixture_dir: FixtureDirGetter,
) -> None:
    url = (fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl").resolve()
    package = Package("demo", "0.1.0", source_type="file", source_url=url.as_posix())
    # Set package.files so the executor will attempt to hash the package
    package.files = [
        {
            "file": "demo-0.1.0-py2.py3-none-any.whl",
            "hash": (
                "sha256:70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a"
            ),
        }
    ]

    executor = Executor(tmp_venv, pool, config, io)
    executor.execute([Install(package)])
    expected_url_reference = {
        "archive_info": {
            "hashes": {
                "sha256": (
                    "70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a"
                )
            },
        },
        "url": url.as_uri(),
    }
    verify_installed_distribution(tmp_venv, package, expected_url_reference)
    assert url.exists(), "source file should not be deleted"


def test_executor_should_write_pep610_url_references_for_non_wheel_files(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    fixture_dir: FixtureDirGetter,
) -> None:
    url = (fixture_dir("distributions") / "demo-0.1.0.tar.gz").resolve()
    package = Package("demo", "0.1.0", source_type="file", source_url=url.as_posix())
    # Set package.files so the executor will attempt to hash the package
    package.files = [
        {
            "file": "demo-0.1.0.tar.gz",
            "hash": (
                "sha256:9fa123ad707a5c6c944743bf3e11a0e80d86cb518d3cf25320866ca3ef43e2ad"
            ),
        }
    ]

    executor = Executor(tmp_venv, pool, config, io)
    executor.execute([Install(package)])
    expected_url_reference = {
        "archive_info": {
            "hashes": {
                "sha256": (
                    "9fa123ad707a5c6c944743bf3e11a0e80d86cb518d3cf25320866ca3ef43e2ad"
                )
            },
        },
        "url": url.as_uri(),
    }
    verify_installed_distribution(tmp_venv, package, expected_url_reference)
    assert url.exists(), "source file should not be deleted"


def test_executor_should_write_pep610_url_references_for_directories(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
    fixture_dir: FixtureDirGetter,
    mocker: MockerFixture,
) -> None:
    url = (fixture_dir("git") / "github.com" / "demo" / "demo").resolve()
    package = Package(
        "demo", "0.1.2", source_type="directory", source_url=url.as_posix()
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    prepare_spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    executor.execute([Install(package)])
    verify_installed_distribution(
        tmp_venv, package, {"dir_info": {}, "url": url.as_uri()}
    )
    assert not prepare_spy.spy_return.exists(), "archive not cleaned up"


def test_executor_should_create_pep610_url_reference_for_relative_directory(
    tmp_path: Path, executor: Executor
) -> None:
    source = tmp_path / "source"
    source.mkdir()

    package = Package("demo", "0.1.2", source_type="directory", source_url="source")

    assert executor._create_directory_url_reference(package) == {
        "dir_info": {},
        "url": source.as_uri(),
    }


def test_executor_should_create_pep610_url_reference_for_relative_file(
    tmp_path: Path, executor: Executor
) -> None:
    source = tmp_path / "source.tar.gz"
    source.write_bytes(b"archive")

    package = Package("demo", "0.1.2", source_type="file", source_url="source.tar.gz")

    assert executor._create_file_url_reference(package) == {
        "archive_info": {},
        "url": source.as_uri(),
    }


def test_executor_should_write_pep610_url_references_for_editable_directories(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
    fixture_dir: FixtureDirGetter,
    mocker: MockerFixture,
) -> None:
    url = (fixture_dir("git") / "github.com" / "demo" / "demo").resolve()
    package = Package(
        "demo",
        "0.1.2",
        source_type="directory",
        source_url=url.as_posix(),
        develop=True,
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    prepare_spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    executor.execute([Install(package)])
    verify_installed_distribution(
        tmp_venv, package, {"dir_info": {"editable": True}, "url": url.as_uri()}
    )
    assert not prepare_spy.spy_return.exists(), "archive not cleaned up"


@pytest.mark.parametrize("is_artifact_cached", [False, True])
def test_executor_should_write_pep610_url_references_for_wheel_urls(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    mocker: MockerFixture,
    fixture_dir: FixtureDirGetter,
    is_artifact_cached: bool,
) -> None:
    if is_artifact_cached:
        link_cached = fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl"
        mocker.patch(
            "poetry.utils.cache.ArtifactCache.get_cached_archive_for_link",
            return_value=link_cached,
        )
    download_spy = mocker.spy(Executor, "_download_archive")

    package = Package(
        "demo",
        "0.1.0",
        source_type="url",
        source_url="https://files.pythonhosted.org/demo-0.1.0-py2.py3-none-any.whl",
    )
    # Set package.files so the executor will attempt to hash the package
    package.files = [
        {
            "file": "demo-0.1.0-py2.py3-none-any.whl",
            "hash": (
                "sha256:70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a"
            ),
        }
    ]

    executor = Executor(tmp_venv, pool, config, io)
    operation = Install(package)
    executor.execute([operation])
    expected_url_reference = {
        "archive_info": {
            "hashes": {
                "sha256": (
                    "70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a"
                )
            },
        },
        "url": package.source_url,
    }
    verify_installed_distribution(tmp_venv, package, expected_url_reference)
    if is_artifact_cached:
        download_spy.assert_not_called()
    else:
        assert package.source_url is not None
        download_spy.assert_called_once_with(
            mocker.ANY,
            operation,
            package.source_url,
            dest=mocker.ANY,
        )
        dest = download_spy.call_args.args[3]
        assert dest.exists(), "cached file should not be deleted"


@pytest.mark.parametrize(
    (
        "is_sdist_cached",
        "is_wheel_cached",
        "expect_artifact_building",
        "expect_artifact_download",
    ),
    [
        (True, False, True, False),
        (True, True, False, False),
        (False, False, True, True),
        (False, True, False, True),
    ],
)
def test_executor_should_write_pep610_url_references_for_non_wheel_urls(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    mocker: MockerFixture,
    fixture_dir: FixtureDirGetter,
    is_sdist_cached: bool,
    is_wheel_cached: bool,
    expect_artifact_building: bool,
    expect_artifact_download: bool,
) -> None:
    built_wheel = fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl"
    mock_prepare = mocker.patch(
        "poetry.installation.chef.Chef._prepare",
        return_value=built_wheel,
    )
    download_spy = mocker.spy(Executor, "_download_archive")

    if is_sdist_cached or is_wheel_cached:
        cached_sdist = fixture_dir("distributions") / "demo-0.1.0.tar.gz"
        cached_wheel = fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl"

        def mock_get_cached_archive_func(
            _cache_dir: Path, *, strict: bool, **__: Any
        ) -> Path | None:
            if is_wheel_cached and not strict:
                return cached_wheel
            if is_sdist_cached:
                return cached_sdist
            return None

        mocker.patch(
            "poetry.utils.cache.ArtifactCache._get_cached_archive",
            side_effect=mock_get_cached_archive_func,
        )

    package = Package(
        "demo",
        "0.1.0",
        source_type="url",
        source_url="https://files.pythonhosted.org/demo-0.1.0.tar.gz",
    )
    # Set package.files so the executor will attempt to hash the package
    package.files = [
        {
            "file": "demo-0.1.0.tar.gz",
            "hash": (
                "sha256:9fa123ad707a5c6c944743bf3e11a0e80d86cb518d3cf25320866ca3ef43e2ad"
            ),
        }
    ]

    executor = Executor(tmp_venv, pool, config, io)
    operation = Install(package)
    executor.execute([operation])
    expected_url_reference = {
        "archive_info": {
            "hashes": {
                "sha256": (
                    "9fa123ad707a5c6c944743bf3e11a0e80d86cb518d3cf25320866ca3ef43e2ad"
                )
            },
        },
        "url": package.source_url,
    }
    verify_installed_distribution(tmp_venv, package, expected_url_reference)

    if expect_artifact_building:
        mock_prepare.assert_called_once()
    else:
        mock_prepare.assert_not_called()

    if expect_artifact_download:
        assert package.source_url is not None
        download_spy.assert_called_once_with(
            mocker.ANY, operation, package.source_url, dest=mocker.ANY
        )
        dest = download_spy.call_args.args[3]
        assert dest.exists(), "cached file should not be deleted"
    else:
        download_spy.assert_not_called()


@pytest.mark.parametrize("source_type", ["url", None])
def test_executor_verifies_sdist_hash_before_building(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    mocker: MockerFixture,
    fixture_dir: FixtureDirGetter,
    source_type: str | None,
) -> None:
    """Building an sdist runs code from it, so an archive that does not match
    the lock file must be rejected before the build starts.
    """
    built_wheel = fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl"
    mock_prepare = mocker.patch(
        "poetry.installation.chef.Chef._prepare", return_value=built_wheel
    )
    sdist = fixture_dir("distributions") / "demo-0.1.0.tar.gz"
    mocker.patch(
        "poetry.utils.cache.ArtifactCache._get_cached_archive", return_value=sdist
    )

    url = "https://files.pythonhosted.org/demo-0.1.0.tar.gz"
    if source_type == "url":
        package = Package("demo", "0.1.0", source_type="url", source_url=url)
    else:
        package = Package("demo", "0.1.0")
        mocker.patch.object(
            Executor, "_download", lambda self, op: self._download_link(op, Link(url))
        )
    # The lock file pins a different hash than the one of the served archive.
    package.files = [{"file": "demo-0.1.0.tar.gz", "hash": "sha256:" + "0" * 64}]

    executor = Executor(tmp_venv, pool, config, io)
    return_code = executor.execute([Install(package)])

    output = io.fetch_output()
    assert return_code == 1, f"\noutput: {output}\n"
    assert "not found in known hashes" in output
    mock_prepare.assert_not_called()
    assert not list(tmp_venv.site_packages.distributions(name=package.name))


@pytest.mark.parametrize(
    "source_url,written_source_url",
    [
        ("https://github.com/demo/demo.git", "https://github.com/demo/demo.git"),
        ("git@github.com:demo/demo.git", "ssh://git@github.com/demo/demo.git"),
    ],
)
@pytest.mark.parametrize("is_artifact_cached", [False, True])
def test_executor_should_write_pep610_url_references_for_git(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
    mocker: MockerFixture,
    fixture_dir: FixtureDirGetter,
    source_url: str,
    written_source_url: str,
    is_artifact_cached: bool,
) -> None:
    if is_artifact_cached:
        link_cached = fixture_dir("distributions") / "demo-0.1.2-py2.py3-none-any.whl"
        mocker.patch(
            "poetry.utils.cache.ArtifactCache.get_cached_archive_for_git",
            return_value=link_cached,
        )
    clone_spy = mocker.spy(Git, "clone")

    source_resolved_reference = "123456"

    package = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference=source_resolved_reference,
        source_url=source_url,
    )

    assert package.source_url == written_source_url

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    prepare_spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    executor.execute([Install(package)])
    verify_installed_distribution(
        tmp_venv,
        package,
        {
            "vcs_info": {
                "vcs": "git",
                "requested_revision": "master",
                "commit_id": "123456",
            },
            "url": package.source_url,
        },
    )

    if is_artifact_cached:
        clone_spy.assert_not_called()
        prepare_spy.assert_not_called()
    else:
        clone_spy.assert_called_once_with(
            url=package.source_url,
            source_root=mocker.ANY,
            revision=source_resolved_reference,
            name=None,
        )
        prepare_spy.assert_called_once()
        assert prepare_spy.spy_return.exists(), "cached file should not be deleted"
        assert (prepare_spy.spy_return.parent / ".created_from_git_dependency").exists()


@pytest.mark.parametrize("disable_cache", [False, True])
def test_executor_should_write_pep610_url_references_for_editable_git(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
    mocker: MockerFixture,
    disable_cache: bool,
) -> None:
    source_resolved_reference = "123456"
    source_url = "https://github.com/demo/demo.git"

    package = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference=source_resolved_reference,
        source_url=source_url,
        develop=True,
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    prepare_spy = mocker.spy(chef, "prepare")
    cache_spy = mocker.spy(artifact_cache, "get_cached_archive_for_git")
    clone_spy = mocker.spy(Git, "clone")

    executor = Executor(tmp_venv, pool, config, io, disable_cache=disable_cache)
    executor._chef = chef
    executor.execute([Install(package)])
    assert package.source_url is not None
    verify_installed_distribution(
        tmp_venv,
        package,
        {
            "dir_info": {"editable": True},
            "url": Path(package.source_url).as_uri(),
        },
    )

    cache_spy.assert_not_called()
    prepare_spy.assert_called_once()
    assert not prepare_spy.spy_return.parent.exists()
    clone_spy.assert_called_once_with(
        url=source_url,
        source_root=tmp_venv.path / "src",
        revision=source_resolved_reference,
        name=None,
    )
    assert Path(package.source_url).is_dir()


@pytest.mark.parametrize("update", [False, True])
def test_executor_should_not_use_git_cache_when_disable_cache_is_true(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
    mocker: MockerFixture,
    fixture_dir: FixtureDirGetter,
    update: bool,
) -> None:
    link_cached = fixture_dir("distributions") / "demo-0.1.2-py2.py3-none-any.whl"
    cache_mock = mocker.patch(
        "poetry.utils.cache.ArtifactCache.get_cached_archive_for_git",
        return_value=link_cached,
    )
    clone_spy = mocker.spy(Git, "clone")
    shared_checkout = tmp_venv.path / "src" / "demo"
    shared_checkout.mkdir(parents=True)

    source_resolved_reference = "123456"
    source_url = "https://github.com/demo/demo.git"

    package = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference=source_resolved_reference,
        source_url=source_url,
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    prepare_spy = mocker.spy(chef, "prepare")

    operation: Install | Update
    if update:
        config.merge({"installer": {"builtin-uninstall": True}})
        old_package = Package("demo", "0.1.1", source_type="git", source_url=source_url)
        operation = Update(old_package, package)
    else:
        operation = Install(package)

    executor = Executor(tmp_venv, pool, config, io, disable_cache=True)
    executor._chef = chef
    assert executor.execute([operation]) == 0
    assert package.source_url == source_url
    verify_installed_distribution(
        tmp_venv,
        package,
        {
            "vcs_info": {
                "vcs": "git",
                "requested_revision": "master",
                "commit_id": source_resolved_reference,
            },
            "url": package.source_url,
        },
    )

    cache_mock.assert_not_called()
    prepare_spy.assert_called_once()
    assert not prepare_spy.spy_return.parent.exists()
    clone_spy.assert_called_once_with(
        url=source_url,
        source_root=mocker.ANY,
        revision=source_resolved_reference,
        name="source",
    )
    clone_root = clone_spy.call_args.kwargs["source_root"]
    assert clone_root != shared_checkout.parent
    assert not clone_root.exists()
    if update:
        assert not shared_checkout.exists()
    else:
        assert not list(shared_checkout.iterdir())


def test_executor_should_cleanup_git_build_directory_on_error(
    env: MockEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    mocker: MockerFixture,
) -> None:
    source_url = "https://github.com/demo/demo.git"
    package = Package("demo", "0.1.2", source_type="git", source_url=source_url)
    executor = Executor(env, pool, config, io, disable_cache=True)
    build = mocker.patch.object(
        executor._chef, "_prepare", side_effect=RuntimeError("build failed")
    )

    assert executor.execute([Install(package)]) == 1
    assert package.source_url == source_url
    build.assert_called_once()
    assert not build.call_args.kwargs["destination"].exists()


def test_executor_should_append_subdirectory_for_git(
    mocker: MockerFixture,
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
) -> None:
    package = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="two",
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    executor.execute([Install(package)])

    archive_arg = spy.call_args[0][0]
    assert archive_arg == tmp_venv.path / "src/subdirectories/two"


def test_executor_should_install_multiple_packages_from_same_git_repository(
    mocker: MockerFixture,
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
) -> None:
    package_a = Package(
        "one",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="one",
    )
    package_b = Package(
        "two",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="two",
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    return_code = executor.execute([Install(package_a), Install(package_b)])

    assert return_code == 0, io.fetch_error()
    assert spy.call_count == 2

    archive_arg = spy.call_args_list[0][0][0]
    assert archive_arg == tmp_venv.path / "src/subdirectories/one"

    archive_arg = spy.call_args_list[1][0][0]
    assert archive_arg == tmp_venv.path / "src/subdirectories/two"


def test_executor_should_abort_if_installing_first_package_from_same_git_repository_fails(
    mocker: MockerFixture,
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
) -> None:
    package_a = Package(
        "non-existent",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="non-existent",
    )
    package_b = Package(
        "two",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="two",
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    return_code = executor.execute([Install(package_a), Install(package_b)])

    assert return_code == 1
    assert spy.call_count == 1

    archive_arg = spy.call_args_list[0][0][0]
    assert archive_arg == tmp_venv.path / "src/subdirectories/non-existent"


def test_executor_should_install_multiple_packages_from_forked_git_repository(
    mocker: MockerFixture,
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
) -> None:
    package_a = Package(
        "one",
        "1.0.0",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="one",
    )
    package_b = Package(
        "two",
        "2.0.0",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/forked_demo/subdirectories.git",
        source_subdirectory="two",
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)
    prepare_spy = mocker.spy(chef, "prepare")

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    return_code = executor.execute([Install(package_a), Install(package_b)])

    assert return_code == 0, io.fetch_error()

    # Verify that the repo for package_a is not re-used for package_b.
    # both repos must be cloned serially into separate directories.
    # If so, executor.prepare() will be called twice.
    assert prepare_spy.call_count == 2


def test_executor_should_write_pep610_url_references_for_git_with_subdirectories(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    artifact_cache: ArtifactCache,
    io: BufferedIO,
    wheel: Path,
) -> None:
    package = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_reference="master",
        source_resolved_reference="123456",
        source_url="https://github.com/demo/subdirectories.git",
        source_subdirectory="two",
    )

    chef = Chef(artifact_cache, tmp_venv, Factory.create_pool(config))
    chef.set_directory_wheel(wheel)

    executor = Executor(tmp_venv, pool, config, io)
    executor._chef = chef
    executor.execute([Install(package)])
    verify_installed_distribution(
        tmp_venv,
        package,
        {
            "vcs_info": {
                "vcs": "git",
                "requested_revision": "master",
                "commit_id": "123456",
            },
            "url": package.source_url,
            "subdirectory": package.source_subdirectory,
        },
    )


@pytest.mark.parametrize(
    ("max_workers", "cpu_count", "side_effect", "expected_workers"),
    [
        (None, 3, None, 7),
        (3, 4, None, 3),
        (8, 3, None, 7),
        (None, 8, NotImplementedError(), 5),
        (2, 8, NotImplementedError(), 2),
        (8, 8, NotImplementedError(), 5),
    ],
)
def test_executor_should_be_initialized_with_correct_workers(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    mocker: MockerFixture,
    max_workers: int | None,
    cpu_count: int | None,
    side_effect: Exception | None,
    expected_workers: int,
) -> None:
    config.merge({"installer": {"max-workers": max_workers}})

    mocker.patch("os.cpu_count", return_value=cpu_count, side_effect=side_effect)

    executor = Executor(tmp_venv, pool, config, io)

    assert executor._max_workers == expected_workers


@pytest.mark.parametrize("failing_method", ["build", "get_requires_for_build"])
@pytest.mark.parametrize(
    "exception",
    [
        CalledProcessError(1, ["pip"], output=b"original error"),
        Exception("original error"),
    ],
)
@pytest.mark.parametrize("editable", [False, True])
@pytest.mark.parametrize("source_type", ["directory", "git", "git subdirectory"])
def test_build_backend_errors_are_reported_correctly_if_caused_by_subprocess(
    failing_method: str,
    exception: Exception,
    editable: bool,
    source_type: str,
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    fixture_dir: FixtureDirGetter,
) -> None:
    error = BuildBackendException(exception, description="hide the original error")
    mocker.patch.object(ProjectBuilder, failing_method, side_effect=error)
    io.set_verbosity(Verbosity.NORMAL)

    executor = Executor(env, pool, config, io)

    package_name = "simple-project"
    package_version = "1.2.3"
    source_reference: str | None = None
    source_sub_directory: str | None = None
    if source_type == "directory":
        source_url = fixture_dir("simple_project").resolve().as_posix()
        source_resolved_reference = None
        pip_url = path_to_url(source_url)
        pip_editable_requirement = source_url
    elif source_type == "git":
        source_url = "https://github.com/demo/demo.git"
        source_reference = "v2.0"
        source_resolved_reference = "12345678"
        pip_url = f"git+{source_url}@{source_reference}"
        pip_editable_requirement = f"{pip_url}#egg={package_name}"
    elif source_type == "git subdirectory":
        source_type = "git"
        source_sub_directory = "one"
        source_url = "https://github.com/demo/subdirectories.git"
        source_reference = "v2.0"
        source_resolved_reference = "12345678"
        pip_base_url = f"git+{source_url}@{source_reference}"
        pip_url = f"{pip_base_url}#subdirectory={source_sub_directory}"
        pip_editable_requirement = (
            f"{pip_base_url}#egg={package_name}&subdirectory={source_sub_directory}"
        )
    else:
        raise ValueError(f"Unknown source type: {source_type}")
    package = Package(
        package_name,
        package_version,
        source_type=source_type,
        source_url=source_url,
        source_reference=source_reference,
        source_resolved_reference=source_resolved_reference,
        source_subdirectory=source_sub_directory,
        develop=editable,
    )
    # must not be included in the error message
    package.python_versions = ">=3.7"

    return_code = executor.execute([Install(package)])

    assert return_code == 1

    assert package.source_url is not None
    if editable:
        pip_command = "pip wheel --no-cache-dir --use-pep517 --editable"
        requirement = pip_editable_requirement
        if source_type == "directory":
            assert Path(requirement).exists()
    else:
        pip_command = "pip wheel --no-cache-dir --use-pep517"
        requirement = f"{package_name} @ {pip_url}"

    version_details = package.source_resolved_reference or package.source_url
    expected_source_string = f"{package_name} ({package_version} {version_details})"
    expected_pip_command = f'{pip_command} "{requirement}"'

    expected_output = f"""
Package operations: 1 install, 0 updates, 0 removals

  - Installing {expected_source_string}

PEP517 build of a dependency failed

hide the original error
"""

    if isinstance(exception, CalledProcessError):
        expected_output += f"\n    | {exception}\n    | \n    | original error\n"

    expected_output += f"""
Note: This error originates from the build backend, and is likely not a problem \
with poetry but one of the following issues with {expected_source_string}

  - not supporting PEP 517 builds
  - not specifying PEP 517 build requirements correctly
  - the build requirements are incompatible with your operating system or Python version
  - the build requirements are missing system dependencies (eg: compilers, libraries, headers).

You can verify this by running {expected_pip_command}.

"""

    assert io.fetch_output() == expected_output


def test_build_backend_error_includes_config_settings_in_pip_command(
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    fixture_dir: FixtureDirGetter,
) -> None:
    """String config setting values must not be iterated per-character."""
    error = BuildBackendException(Exception("build failed"), description="build failed")
    mocker.patch.object(ProjectBuilder, "build", side_effect=error)
    io.set_verbosity(Verbosity.NORMAL)

    config.merge(
        {
            "installer": {
                "build-config-settings": {
                    "simple-project": {
                        "CC": "gcc",
                        "--build-option": ["--one", "--two"],
                    },
                },
            },
        }
    )

    executor = Executor(env, pool, config, io)
    source_url = fixture_dir("simple_project").resolve().as_posix()
    package = Package(
        "simple-project", "1.2.3", source_type="directory", source_url=source_url
    )

    executor.execute([Install(package)])

    output = io.fetch_output()
    assert "--config-settings='CC=gcc'" in output
    assert "--config-settings='--build-option=--one'" in output
    assert "--config-settings='--build-option=--two'" in output


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
@pytest.mark.parametrize("stderr", [None, "Errör on stderr"])
def test_build_backend_errors_are_reported_correctly_if_caused_by_subprocess_encoding(
    encoding: str,
    stderr: str | None,
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    fixture_dir: FixtureDirGetter,
) -> None:
    """Test that the output of the subprocess is decoded correctly."""
    stdout = "Errör on stdout"
    error = BuildBackendException(
        CalledProcessError(
            1,
            ["pip"],
            output=stdout.encode(encoding),
            stderr=stderr.encode(encoding) if stderr else None,
        )
    )
    mocker.patch.object(ProjectBuilder, "get_requires_for_build", side_effect=error)
    io.set_verbosity(Verbosity.NORMAL)

    executor = Executor(env, pool, config, io)

    directory_package = Package(
        "simple-project",
        "1.2.3",
        source_type="directory",
        source_url=fixture_dir("simple_project").resolve().as_posix(),
    )

    return_code = executor.execute([Install(directory_package)])

    assert return_code == 1
    assert (stderr or stdout) in io.fetch_output()


def test_build_system_requires_not_available(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    fixture_dir: FixtureDirGetter,
) -> None:
    io.set_verbosity(Verbosity.NORMAL)

    executor = Executor(env, pool, config, io)

    package_name = "simple-project"
    package_version = "1.2.3"
    directory_package = Package(
        package_name,
        package_version,
        source_type="directory",
        source_url=fixture_dir("build_system_requires_not_available")
        .resolve()
        .as_posix(),
    )

    return_code = executor.execute([Install(directory_package)])

    assert return_code == 1

    package_url = directory_package.source_url
    expected_start = f"""\
Package operations: 1 install, 0 updates, 0 removals

  - Installing {package_name} ({package_version} {package_url})

  SolveFailureError

  Because -root- depends on poetry-core (0.999) which doesn't match any versions,\
 version solving failed.
"""
    expected_end = "Cannot resolve build-system.requires for simple-project."

    output = io.fetch_output().strip()
    assert output.startswith(expected_start)
    assert output.endswith(expected_end)


def test_build_system_requires_install_failure(
    mocker: MockerFixture,
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    fixture_dir: FixtureDirGetter,
) -> None:
    mocker.patch("poetry.installation.installer.Installer.run", return_value=1)
    mocker.patch("cleo.io.buffered_io.BufferedIO.fetch_output", return_value="output")
    mocker.patch("cleo.io.buffered_io.BufferedIO.fetch_error", return_value="error")
    io.set_verbosity(Verbosity.NORMAL)

    executor = Executor(env, pool, config, io)

    package_name = "simple-project"
    package_version = "1.2.3"
    directory_package = Package(
        package_name,
        package_version,
        source_type="directory",
        source_url=fixture_dir("simple_project").resolve().as_posix(),
    )

    return_code = executor.execute([Install(directory_package)])

    assert return_code == 1

    package_url = directory_package.source_url
    expected_start = f"""\
Package operations: 1 install, 0 updates, 0 removals

  - Installing {package_name} ({package_version} {package_url})

  IsolatedBuildInstallError

  Failed to install poetry-core>=1.1.0a7.
  \

  Output:
  output
  \

  Error:
  error

"""
    expected_end = "Cannot install build-system.requires for simple-project."

    mocker.stopall()  # to get real output
    output = io.fetch_output().strip()

    assert output.startswith(expected_start)
    assert output.endswith(expected_end)


def test_other_error(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    fixture_dir: FixtureDirGetter,
) -> None:
    io.set_verbosity(Verbosity.NORMAL)

    executor = Executor(env, pool, config, io)

    package_name = "simple-project"
    package_version = "1.2.3"
    directory_package = Package(
        package_name,
        package_version,
        source_type="directory",
        source_url=fixture_dir("non-existing").resolve().as_posix(),
    )

    return_code = executor.execute([Install(directory_package)])

    assert return_code == 1

    package_url = directory_package.source_url
    expected_start = f"""\
Package operations: 1 install, 0 updates, 0 removals

  - Installing {package_name} ({package_version} {package_url})

  FileNotFoundError
"""
    expected_end = "Cannot install simple-project."

    output = io.fetch_output().strip()
    assert output.startswith(expected_start)
    assert output.endswith(expected_end)


@pytest.mark.parametrize(
    "package_files,expected_url_reference",
    [
        (
            [
                {
                    "file": "demo-0.1.0.tar.gz",
                    "hash": "sha512:766ecf369b6bdf801f6f7bbfe23923cc9793d633a55619472cd3d5763f9154711fbf57c8b6ca74e4a82fa9bd8380af831e7b8668e68e362669fc60b1d81d79ad",
                },
                {
                    "file": "demo-0.1.0.tar.gz",
                    "hash": "md5:d1912c917363a64e127318655f7d1fe7",
                },
                {
                    "file": "demo-0.1.0.whl",
                    "hash": "sha256:70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a",
                },
            ],
            {
                "archive_info": {
                    "hashes": {
                        "sha512": "766ecf369b6bdf801f6f7bbfe23923cc9793d633a55619472cd3d5763f9154711fbf57c8b6ca74e4a82fa9bd8380af831e7b8668e68e362669fc60b1d81d79ad"
                    },
                },
            },
        ),
        (
            [
                {
                    "file": "demo-0.1.0.tar.gz",
                    "hash": "md5:d1912c917363a64e127318655f7d1fe7",
                }
            ],
            {
                "archive_info": {
                    "hashes": {"md5": "d1912c917363a64e127318655f7d1fe7"},
                },
            },
        ),
        (
            [
                {
                    "file": "demo-0.1.0.tar.gz",
                    "hash": "sha3_512:196f4af9099185054ed72ca1d4c57707da5d724df0af7c3dfcc0fd018b0e0533908e790a291600c7d196fe4411b4f5f6db45213fe6e5cd5512bf18b2e9eff728",
                },
                {
                    "file": "demo-0.1.0.tar.gz",
                    "hash": "sha512:766ecf369b6bdf801f6f7bbfe23923cc9793d633a55619472cd3d5763f9154711fbf57c8b6ca74e4a82fa9bd8380af831e7b8668e68e362669fc60b1d81d79ad",
                },
                {
                    "file": "demo-0.1.0.tar.gz",
                    "hash": "md5:d1912c917363a64e127318655f7d1fe7",
                },
                {
                    "file": "demo-0.1.0.whl",
                    "hash": "sha256:70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a",
                },
            ],
            {
                "archive_info": {
                    "hashes": {
                        "sha3_512": "196f4af9099185054ed72ca1d4c57707da5d724df0af7c3dfcc0fd018b0e0533908e790a291600c7d196fe4411b4f5f6db45213fe6e5cd5512bf18b2e9eff728"
                    },
                },
            },
        ),
    ],
)
def test_executor_known_hashes(
    package_files: list[PackageFile],
    expected_url_reference: dict[str, Any],
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    fixture_dir: FixtureDirGetter,
) -> None:
    package_source_url: Path = (
        fixture_dir("distributions") / "demo-0.1.0.tar.gz"
    ).resolve()
    package = Package(
        "demo", "0.1.0", source_type="file", source_url=package_source_url.as_posix()
    )
    package.files = package_files
    executor = Executor(tmp_venv, pool, config, io)
    executor.execute([Install(package)])
    expected_url_reference["url"] = package_source_url.as_uri()
    verify_installed_distribution(tmp_venv, package, expected_url_reference)


def test_executor_rejects_an_archive_not_listed_in_the_lock_file(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    fixture_dir: FixtureDirGetter,
) -> None:
    """The served filename must not decide whether the hash is checked. A lock
    file that pins hashes has to reject an archive it does not list.
    """
    url = (fixture_dir("distributions") / "demo-0.1.0.tar.gz").resolve()
    package = Package("demo", "0.1.0", source_type="file", source_url=url.as_posix())
    # The lock pins a hash, but under a filename the served archive does not use.
    package.files = [
        {
            "file": "demo-0.1.0-py2.py3-none-any.whl",
            "hash": "sha256:" + "0" * 64,
        },
    ]

    executor = Executor(tmp_venv, pool, config, io)
    return_code = executor.execute([Install(package)])

    distributions = list(tmp_venv.site_packages.distributions(name=package.name))
    assert len(distributions) == 0

    output = io.fetch_output()
    assert return_code == 1, f"\noutput: {output}\n"
    assert "is not listed in the lock file" in output


def test_executor_no_supported_hash_types(
    tmp_venv: VirtualEnv,
    pool: RepositoryPool,
    config: Config,
    io: BufferedIO,
    fixture_dir: FixtureDirGetter,
) -> None:
    url = (fixture_dir("distributions") / "demo-0.1.0.tar.gz").resolve()
    package = Package("demo", "0.1.0", source_type="file", source_url=url.as_posix())
    # Set package.files so the executor will attempt to hash the package
    package.files = [
        {
            "file": "demo-0.1.0.tar.gz",
            "hash": "hash_blah:1234567890abcdefghijklmnopqrstyzwxyz",
        },
        {
            "file": "demo-0.1.0.whl",
            "hash": "sha256:70e704135718fffbcbf61ed1fc45933cfd86951a744b681000eaaa75da31f17a",
        },
    ]

    executor = Executor(tmp_venv, pool, config, io)
    return_code = executor.execute([Install(package)])
    distributions = list(tmp_venv.site_packages.distributions(name=package.name))
    assert len(distributions) == 0

    output = io.fetch_output()
    error = io.fetch_error()
    assert return_code == 1, f"\noutput: {output}\nerror: {error}\n"
    assert "No usable hash type(s) for demo" in output
    assert "hash_blah:1234567890abcdefghijklmnopqrstyzwxyz" in output


def test_executor_remove_uses_run_pip_by_default(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
) -> None:
    executor = Executor(env, pool, config, io)
    package = Package("attrs", "17.4.0")

    assert executor._remove(package) == 0
    assert len(env.executed) == 1
    assert env.executed[0][-3:] == ["uninstall", "attrs", "-y"]


def test_executor_remove_uses_builtin_when_enabled(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
) -> None:
    config.merge({"installer": {"builtin-uninstall": True}})
    fake_pathset = mocker.MagicMock()
    uninstall_mock = mocker.patch(
        "poetry.installation.executor.uninstall_distribution",
        return_value=fake_pathset,
    )

    executor = Executor(env, pool, config, io)
    package = Package("attrs", "17.4.0")

    assert executor._remove(package) == 0
    assert env.executed == []
    uninstall_mock.assert_called_once_with(env, "attrs")


def test_executor_remove_builtin_skips_when_not_installed(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
) -> None:
    config.merge({"installer": {"builtin-uninstall": True}})
    mocker.patch(
        "poetry.installation.executor.uninstall_distribution",
        return_value=None,
    )

    executor = Executor(env, pool, config, io)
    package = Package("ghost", "1.0.0")

    assert executor._remove(package) == 0
    assert env.executed == []


def test_executor_remove_builtin_end_to_end_removes_files(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
) -> None:
    # End-to-end: with the builtin uninstaller enabled, Executor._remove must
    # actually delete an installed distribution's files from disk. Unlike the
    # wiring tests above, uninstall_distribution is NOT mocked here.
    config.merge({"installer": {"builtin-uninstall": True}})

    purelib = Path(env.paths["purelib"])
    purelib.mkdir(parents=True, exist_ok=True)

    pkg_dir = purelib / "demo"
    pkg_dir.mkdir()
    init_py = pkg_dir / "__init__.py"
    init_py.write_text("# demo\n", encoding="utf-8")

    dist_info = purelib / "demo-1.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n", encoding="utf-8"
    )
    with (dist_info / "RECORD").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(("demo/__init__.py", "", ""))
        writer.writerow(("demo-1.0.0.dist-info/METADATA", "", ""))
        writer.writerow(("demo-1.0.0.dist-info/RECORD", "", ""))

    executor = Executor(env, pool, config, io)

    assert executor._remove(Package("demo", "1.0.0")) == 0
    # No pip subprocess was spawned ...
    assert env.executed == []
    # ... and the distribution's files (and .dist-info) are gone from disk.
    assert not init_py.exists()
    assert not pkg_dir.exists()
    assert not dist_info.exists()


def test_uninstall_builtin_failure_propagates(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
) -> None:
    # The builtin uninstaller raises when a file cannot be removed. On a
    # standalone uninstall operation that error must propagate (so the operation
    # is reported as Failed) rather than being swallowed into a success.
    config.merge({"installer": {"builtin-uninstall": True}})
    mocker.patch(
        "poetry.installation.executor.uninstall_distribution",
        side_effect=OSError("cannot remove file"),
    )

    executor = Executor(env, pool, config, io)
    operation = Uninstall(Package("demo", "1.0.0"))

    with pytest.raises(OSError, match="cannot remove file"):
        executor._do_execute_operation(operation)

    # No pip subprocess is involved on the builtin path.
    assert env.executed == []


def _make_update_op(tmp_path: Path) -> Update:
    initial = Package(
        "demo",
        "1.0.0",
        source_type="file",
        source_url=str(tmp_path / "demo-1.0.0-py3-none-any.whl"),
    )
    target = Package(
        "demo",
        "2.0.0",
        source_type="file",
        source_url=str(tmp_path / "demo-2.0.0-py3-none-any.whl"),
    )
    return Update(initial, target)


def test_update_uninstalls_then_installs_when_uninstall_succeeds(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    config.merge({"installer": {"builtin-uninstall": True}})
    uninstall_mock = mocker.patch(
        "poetry.installation.executor.uninstall_distribution",
        return_value=mocker.Mock(),
    )
    wheel_install = mocker.patch.object(WheelInstaller, "install")
    fake_archive = tmp_path / "demo-2.0.0-py3-none-any.whl"
    fake_archive.write_bytes(b"")
    mocker.patch.object(Executor, "_prepare_archive", return_value=fake_archive)

    executor = Executor(env, pool, config, io)
    assert executor._install(_make_update_op(tmp_path)) == 0

    # The old version is uninstalled and the new version is then installed.
    uninstall_mock.assert_called_once_with(env, "demo")
    wheel_install.assert_called_once()


def test_update_continues_when_builtin_uninstall_returns_none(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    config.merge({"installer": {"builtin-uninstall": True}})
    uninstall_mock = mocker.patch(
        "poetry.installation.executor.uninstall_distribution",
        return_value=None,
    )
    wheel_install = mocker.patch.object(WheelInstaller, "install")
    fake_archive = tmp_path / "demo-2.0.0-py3-none-any.whl"
    fake_archive.write_bytes(b"")
    mocker.patch.object(Executor, "_prepare_archive", return_value=fake_archive)

    executor = Executor(env, pool, config, io)
    assert executor._install(_make_update_op(tmp_path)) == 0

    # A no-op builtin uninstall must not block installing the new wheel.
    uninstall_mock.assert_called_once_with(env, "demo")
    wheel_install.assert_called_once()
    assert env.executed == []


def test_update_aborts_install_when_builtin_uninstall_fails(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    # The builtin uninstaller raises when a file cannot be removed. The update
    # must be aborted so the new version is not installed over the old one.
    config.merge({"installer": {"builtin-uninstall": True}})
    mocker.patch(
        "poetry.installation.executor.uninstall_distribution",
        side_effect=OSError("cannot remove file"),
    )
    wheel_install = mocker.patch.object(WheelInstaller, "install")
    fake_archive = tmp_path / "demo-2.0.0-py3-none-any.whl"
    fake_archive.write_bytes(b"")
    mocker.patch.object(Executor, "_prepare_archive", return_value=fake_archive)

    executor = Executor(env, pool, config, io)
    with pytest.raises(OSError, match="cannot remove file"):
        executor._install(_make_update_op(tmp_path))

    # The new version must not be installed over the old one.
    wheel_install.assert_not_called()


def test_update_propagates_pip_uninstall_interrupt(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    # pip path; pip uninstall is interrupted (-2). _install must surface
    # that code without attempting the subsequent wheel install.
    mocker.patch.object(Executor, "run_pip", return_value=-2)
    wheel_install = mocker.patch.object(WheelInstaller, "install")
    fake_archive = tmp_path / "demo-2.0.0-py3-none-any.whl"
    fake_archive.write_bytes(b"")
    mocker.patch.object(Executor, "_prepare_archive", return_value=fake_archive)

    executor = Executor(env, pool, config, io)
    assert executor._install(_make_update_op(tmp_path)) == -2
    wheel_install.assert_not_called()


def test_update_install_failure_propagates_with_pip_path(
    config: Config,
    pool: RepositoryPool,
    io: BufferedIO,
    env: MockEnv,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    # Default config: builtin-uninstall is False, so the pip path is used and the
    # builtin uninstaller is not involved. An install failure must still propagate.
    uninstall_mock = mocker.patch("poetry.installation.executor.uninstall_distribution")
    mocker.patch.object(
        WheelInstaller, "install", side_effect=RuntimeError("install blew up")
    )
    fake_archive = tmp_path / "demo-2.0.0-py3-none-any.whl"
    fake_archive.write_bytes(b"")
    mocker.patch.object(Executor, "_prepare_archive", return_value=fake_archive)

    executor = Executor(env, pool, config, io)
    with pytest.raises(RuntimeError, match="install blew up"):
        executor._install(_make_update_op(tmp_path))

    # builtin uninstaller must not be involved on the pip path
    uninstall_mock.assert_not_called()
    # pip uninstall was invoked for the initial version
    assert any(cmd[-3:] == ["uninstall", "demo", "-y"] for cmd in env.executed)
