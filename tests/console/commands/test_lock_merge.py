from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cleo.testers.application_tester import ApplicationTester
from poetry.core.constraints.version import Version

from poetry.console.application import Application
from poetry.puzzle.exceptions import SolverProblemError
from poetry.repositories.pypi_repository import PyPiRepository
from tests.helpers import MOCK_DEFAULT_GIT_REVISION
from tests.helpers import get_dependency
from tests.helpers import get_package


if TYPE_CHECKING:
    from poetry.poetry import Poetry
    from tests.helpers import DummyRepository
    from tests.types import CommandTesterFactory
    from tests.types import FixtureDirGetter
    from tests.types import ProjectFactory


METADATA = '[metadata]\nlock-version = "2.1"\ncontent-hash = "old"\n'


def package(name: str, version: str) -> str:
    return f"""\
[[package]]
name = "{name}"
version = "{version}"
optional = false
python-versions = "*"
groups = ["main"]
files = []
"""


def conflict(ours: str, theirs: str) -> str:
    return f"<<<<<<< HEAD\n{ours}=======\n{theirs}>>>>>>> feature\n"


@pytest.mark.parametrize(
    ("requirement", "options", "version"),
    [("both", "", "1.1"), ("both<1.1", "", "1.0"), ("both", "--regenerate", "2.0")],
)
def test_lock_uses_both_sides_as_preferences(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    repo: DummyRepository,
    requirement: str,
    options: str,
    version: str,
) -> None:
    for name in ("ours", "theirs", "both"):
        for v in ("1.0", "1.1", "2.0"):
            repo.add_package(get_package(name, v))

    poetry = project_factory(
        name="merged",
        pyproject_content=f"""\
[project]
name = "merged"
version = "0.1"
dependencies = ["ours", "theirs", "{requirement}"]
""",
        poetry_lock_content=conflict(
            package("ours", "1.0") + package("both", "1.0"),
            package("theirs", "1.0") + package("both", "1.1"),
        )
        + package("removed", "1.0")
        + METADATA,
        use_test_locker=False,
    )
    tester = command_tester_factory("lock", poetry=poetry)
    assert tester.execute(options) == 0
    assert ("Resolving merge conflicts" in tester.io.fetch_output()) == (not options)
    assert poetry.locker.is_fresh()
    pin = "2.0" if options else "1.0"
    assert {
        (p.name, p.version.text) for p in poetry.locker.locked_repository().packages
    } == {("ours", pin), ("theirs", pin), ("both", version)}


def test_lock_solves_incompatible_transitive_updates(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    repo: DummyRepository,
) -> None:
    for version in ("1.0", "2.0"):
        parent = get_package("parent", version)
        parent.add_dependency(get_dependency("child", version))
        repo.add_package(parent)
        repo.add_package(get_package("child", version))

    poetry = project_factory(
        name="merged",
        dependencies={"parent": "*", "child": "<2"},
        install_deps=False,
        poetry_lock_content=conflict(
            package("parent", "2.0") + package("child", "2.0"),
            package("parent", "1.0") + package("child", "1.0"),
        )
        + METADATA,
        use_test_locker=False,
    )
    assert command_tester_factory("lock", poetry=poetry).execute() == 0
    assert [
        (p.name, p.version.text) for p in poetry.locker.locked_repository().packages
    ] == [("child", "1.0"), ("parent", "1.0")]


def test_lock_keeps_multiple_versions_for_markers(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    repo: DummyRepository,
) -> None:
    for version in ("1.0", "1.1", "2.0", "2.1"):
        repo.add_package(get_package("demo", version))

    poetry = project_factory(
        name="merged",
        pyproject_content="""\
[project]
name = "merged"
version = "0.1"
dependencies = ["demo<2 ; sys_platform == 'win32'", "demo>=2 ; sys_platform != 'win32'"]
""",
        poetry_lock_content=conflict(
            package("demo", "1.0")
            + "markers = 'sys_platform == \"win32\"'\n"
            + package("demo", "2.0")
            + "markers = 'sys_platform != \"win32\"'\n",
            package("demo", "1.1"),
        )
        + METADATA,
        use_test_locker=False,
    )
    assert command_tester_factory("lock", poetry=poetry).execute() == 0
    assert [
        (p["version"], p["markers"]) for p in poetry.locker.lock_data["package"]
    ] == [("1.1", 'sys_platform == "win32"'), ("2.0", 'sys_platform != "win32"')]


@pytest.mark.parametrize("cached", ["old", "other"])
def test_lock_rebuilds_metadata(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    cached: str,
) -> None:
    repo = PyPiRepository(fallback=False)
    release = repo.package("six", Version.parse("1.11.0"))
    stale = repo.get_release_info(release.name, release.version).asdict()
    stale["files"] = [{"file": "six.whl", "hash": f"sha256:{cached}"}]
    repo._release_cache.put("six:1.11.0", stale)
    content = (
        conflict("# old header\n", "# new header\n")
        + '[[package]]\nname = "six"\nversion = "1.11.0"\n'
        + 'optional = false\npython-versions = "*"\n'
        + conflict(
            'groups = ["docs"]\n', 'groups = ["dev"]\nmarkers = "os_name == \'nt\'"\n'
        )
        + "files = [\n"
        + conflict(
            '{file="six.whl", hash="sha256:old"},\n',
            '{file="six.whl", hash="sha256:other"},\n',
        )
        + "]\n[package.extras]\n"
        + conflict('old = ["other"]\n', 'other = ["old"]\n')
        + "[extras]\n"
        + conflict('unused = ["six"]\n', "")
        + METADATA
    )
    poetry = project_factory(
        name="merged",
        dependencies={"six": "*"},
        install_deps=False,
        poetry_lock_content=content,
        use_test_locker=False,
    )
    poetry.pool.add_repository(repo)
    assert command_tester_factory("lock", poetry=poetry).execute() == 0
    assert poetry.locker.is_fresh()
    data = poetry.locker.lock_data
    assert "extras" not in data
    [entry] = data["package"]
    assert entry["files"] == [
        {"file": f["file"], "hash": f["hash"]} for f in release.files
    ]
    assert entry["groups"] == ["main"]
    assert "markers" not in entry
    assert "extras" not in entry


@pytest.mark.parametrize("source", ["git", "url", "directory", "file"])
def test_lock_refreshes_conflicting_direct_origins(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    fixture_dir: FixtureDirGetter,
    repo: DummyRepository,
    source: str,
) -> None:
    repo.add_package(get_package("pendulum", "1.4.4"))
    wheel = "distributions/demo-0.1.0-py2.py3-none-any.whl"
    url = {
        "git": "https://github.com/demo/demo.git",
        "url": f"https://files.pythonhosted.org/{wheel}",
        "directory": fixture_dir("git/github.com/demo/demo").as_posix(),
        "file": fixture_dir(wheel).as_posix(),
    }[source]
    key = "path" if source in {"directory", "file"} else source
    origin = f'[package.source]\ntype = "{source}"\nurl = "{url}"\n'
    if source == "git":
        origin += 'reference = "HEAD"\n'
        origin += conflict(
            'resolved_reference = "aaaaaaa"\n', 'resolved_reference = "bbbbbbb"\n'
        )
    else:
        origin = conflict(origin, origin.replace(url, url + ".old"))

    poetry = project_factory(
        name="merged",
        pyproject_content=f"""\
[tool.poetry]
package-mode = false
[tool.poetry.dependencies]
demo = {{ {key} = "{url}" }}
""",
        poetry_lock_content=package("demo", "0.1.0") + origin + METADATA,
        use_test_locker=False,
    )
    assert command_tester_factory("lock", poetry=poetry).execute() == 0
    demo, pendulum = poetry.locker.locked_repository().packages
    assert pendulum.name == "pendulum"
    assert demo.source_type == source
    assert demo.source_url == url
    if source == "git":
        assert demo.source_resolved_reference == MOCK_DEFAULT_GIT_REVISION
    if source in {"file", "url"}:
        assert demo.files and demo.files[0]["hash"].startswith("sha256:")


def test_lock_ignores_removed_repository(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    repo: DummyRepository,
) -> None:
    for version in ("1.0", "2.0"):
        repo.add_package(get_package("demo", version))
    poetry = project_factory(
        name="merged",
        dependencies={"demo": "*"},
        install_deps=False,
        poetry_lock_content=conflict(
            package("demo", "2.0")
            + '[package.source]\ntype = "legacy"\nurl = "https://old.org"\nreference = "old"\n',
            package("demo", "1.0"),
        )
        + METADATA,
        use_test_locker=False,
    )
    assert command_tester_factory("lock", poetry=poetry).execute() == 0
    [demo] = poetry.locker.locked_repository().packages
    assert demo.version.text == "1.0"
    assert demo.source_type is None


@pytest.mark.parametrize(
    ("start", "base", "end", "newline"),
    [
        ("<<<<<<<", "", ">>>>>>>", "\n"),
        ("<<<<<<<<<< our branch", "", ">>>>>>>>>> their branch", "\r\n"),
        ("<<<<<<< HEAD", "||||||| base\ninvalid toml\n", ">>>>>>> a b", "\n"),
        ("<<<<<<< HEAD", "|||||||\n" + conflict("x\n", "y\n"), ">>>>>>> branch", "\n"),
    ],
)
def test_lock_resolves_content_hash_conflict(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    start: str,
    base: str,
    end: str,
    newline: str,
) -> None:
    poetry = project_factory(name="merged", use_test_locker=False)
    separator = "=" * len(start.split()[0])
    content = f"""\
# café
package = []
[metadata]
lock-version = "2.1"
{start}
content-hash = "ours"
{base}{separator}
content-hash = "theirs"
{end}
"""
    lock = poetry.locker.lock
    lock.write_bytes(content.replace("\n", newline).encode())
    assert command_tester_factory("lock", poetry=poetry).execute() == 0
    assert poetry.locker.is_fresh()
    assert (b"\r\n" in lock.read_bytes()) == (newline == "\r\n")


@pytest.mark.parametrize("version", ["1.1", "2.0", "2.2", "0.9", "3.0"])
def test_lock_checks_both_lock_versions(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    repo: DummyRepository,
    version: str,
) -> None:
    for v in ("1.0", "2.0"):
        repo.add_package(get_package("demo", v))
    other = package("demo", "1.0") + METADATA.replace("2.1", version)
    if version == "1.1":
        other = other.replace("files = []", "") + "[metadata.files]\ndemo = []\n"
    poetry = project_factory(
        name="merged",
        dependencies={"demo": "*"},
        install_deps=False,
        poetry_lock_content=conflict("package = []\n" + METADATA, other),
        use_test_locker=False,
    )
    tester = command_tester_factory("lock", poetry=poetry)
    if version in {"0.9", "3.0"}:
        before = poetry.locker.lock.read_bytes()
        with pytest.raises(RuntimeError, match="not compatible"):
            tester.execute()
        assert poetry.locker.lock.read_bytes() == before
    else:
        assert tester.execute() == 0
        assert poetry.locker.lock_data["package"][0]["version"] == "1.0"


@pytest.mark.parametrize(
    "markers",
    [
        "<<<<<<< HEAD\n=======\n",
        "<<<<<<< HEAD\n>>>>>>> branch\n",
        "<<<<<<< HEAD\n========\n>>>>>>> branch\n",
        "<<<<<<< HEAD\n=======\n=======\n>>>>>>> branch\n",
        "<<<<<<< HEAD\n=======\n||||||| base\n>>>>>>> branch\n",
        conflict("", "") + "<<<<<<< HEAD\n",
        conflict("", "") + ">>>>>>> branch\n",
        conflict("not valid TOML\n", ""),
        conflict("", "not valid TOML\n"),
        conflict("", "[broken]\n"),
    ],
)
def test_lock_rejects_broken_conflicts(
    project_factory: ProjectFactory,
    command_tester_factory: CommandTesterFactory,
    markers: str,
) -> None:
    poetry = project_factory(
        name="merged",
        use_test_locker=False,
        poetry_lock_content=markers + "package = []\n" + METADATA,
    )
    before = poetry.locker.lock.read_bytes()
    with pytest.raises(RuntimeError, match="Unable to read the lock file"):
        command_tester_factory("lock", poetry=poetry).execute()
    assert poetry.locker.lock.read_bytes() == before


@pytest.fixture
def conflicted_project(project_factory: ProjectFactory) -> Poetry:
    return project_factory(
        name="merged",
        dependencies={"demo": "1.0"},
        use_test_locker=False,
        poetry_lock_content=package("demo", "1.0")
        + conflict(METADATA, METADATA.replace("old", "new")),
    )


@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("check", "--lock"),
        ("install", ""),
        ("add", "other==1.0"),
        ("remove", "demo"),
        ("update", ""),
        ("show", ""),
    ],
)
def test_other_commands_refuse_conflicts(
    command_tester_factory: CommandTesterFactory,
    conflicted_project: Poetry,
    repo: DummyRepository,
    command: str,
    options: str,
) -> None:
    repo.add_package(get_package("other", "1.0"))
    lock = conflicted_project.locker.lock
    pyproject = conflicted_project.file.path
    before = lock.read_bytes(), pyproject.read_bytes()
    with pytest.raises(RuntimeError, match=r"unresolved merge conflicts.*poetry lock"):
        command_tester_factory(command, poetry=conflicted_project).execute(options)
    assert (lock.read_bytes(), pyproject.read_bytes()) == before


def test_lock_readers_refuse_conflicts(conflicted_project: Poetry) -> None:
    locker = conflicted_project.locker
    for read in (locker.is_fresh, locker.locked_repository, locker.locked_packages):
        with pytest.raises(
            RuntimeError, match=r"unresolved merge conflicts.*poetry lock"
        ):
            read()


def test_lock_requires_resolved_pyproject(conflicted_project: Poetry) -> None:
    pyproject = conflicted_project.file.path
    pyproject.write_text(conflict("# ours\n", "# theirs\n"), encoding="utf-8")
    lock = conflicted_project.locker.lock
    before = lock.read_bytes()

    tester = ApplicationTester(Application())
    assert tester.execute(f'lock -C "{pyproject.parent.as_posix()}"') == 1
    assert "pyproject.toml" in tester.io.fetch_error()
    assert lock.read_bytes() == before


def test_failed_solve_leaves_conflicts_intact(
    command_tester_factory: CommandTesterFactory,
    project_factory: ProjectFactory,
    repo: DummyRepository,
) -> None:
    parent = get_package("parent", "1.0")
    parent.add_dependency(get_dependency("child", "1.0"))
    repo.add_package(parent)
    repo.add_package(get_package("child", "1.0"))
    repo.add_package(get_package("child", "2.0"))
    poetry = project_factory(
        name="merged",
        dependencies={"parent": "1.0", "child": "2.0"},
        install_deps=False,
        poetry_lock_content=conflict(
            package("parent", "1.0") + package("child", "1.0"), package("child", "2.0")
        )
        + METADATA,
        use_test_locker=False,
    )
    before = poetry.locker.lock.read_bytes()
    with pytest.raises(SolverProblemError):
        command_tester_factory("lock", poetry=poetry).execute()
    assert poetry.locker.lock.read_bytes() == before
