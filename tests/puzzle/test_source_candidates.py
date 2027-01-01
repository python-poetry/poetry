from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cleo.io.buffered_io import BufferedIO
from cleo.io.outputs.output import Verbosity
from packaging.utils import canonicalize_name
from poetry.core.packages.package import Package
from poetry.core.packages.vcs_dependency import VCSDependency

from poetry.puzzle import Solver
from poetry.puzzle.exceptions import SolverProblemError
from tests.helpers import get_dependency
from tests.helpers import get_package


if TYPE_CHECKING:
    from cleo.io.null_io import NullIO
    from poetry.core.packages.project_package import ProjectPackage
    from pytest_mock import MockerFixture

    from poetry.repositories import Repository
    from poetry.repositories import RepositoryPool


@pytest.fixture
def git(solver: Solver, mocker: MockerFixture) -> Package:
    origin = Package(
        "lib",
        "2.0",
        source_type="git",
        source_url="https://example.org/lib.git",
        source_reference="main",
        source_resolved_reference="abc123",
    )
    mocker.patch.object(
        solver.provider, "_search_for_vcs", side_effect=lambda _: origin.clone()
    )
    return origin


def git_requirement() -> VCSDependency:
    return VCSDependency("lib", "git", "https://example.org/lib.git", branch="main")


def add_extra(package: Package, name: str) -> None:
    dep = get_dependency(name, {"markers": "extra == 'x'"}, optional=True)
    package.add_dependency(dep)
    package.extras = {canonicalize_name("x"): [dep]}


def test_named_repository_can_introduce_a_git_only_dependency(
    package: ProjectPackage, repo: Repository, solver: Solver, git: Package
) -> None:
    package.add_dependency(get_dependency("parent", {"source": "repo"}))
    package.add_dependency(get_dependency("lib"))
    parent = Package("parent", "1", source_type="legacy", source_reference="repo")
    parent.add_dependency(git_requirement())
    repo.add_package(parent)

    assert solver.solve().get_solved_packages().keys() == {parent, git}


def test_named_repository_in_debug_output(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool
) -> None:
    package.add_dependency(get_dependency("lib", {"source": "repo"}))
    lib = Package("lib", "1", source_type="legacy", source_reference="repo")
    repo.add_package(lib)
    io = BufferedIO(decorated=False)
    io.set_verbosity(Verbosity.DEBUG)

    assert Solver(package, pool, [], [], io).solve().get_solved_packages().keys() == {
        lib
    }
    assert "lib from repo" in io.fetch_output()


def test_source_failure_explains_both_parent_versions(
    package: ProjectPackage, repo: Repository, solver: Solver, git: Package
) -> None:
    package.add_dependency(get_dependency("parent"))
    older = get_package("parent", "1")
    older.add_dependency(get_dependency("lib"))
    newer = get_package("parent", "2")
    newer.add_dependency(git_requirement())
    git.add_dependency(get_dependency("missing"))
    repo.add_package(older)
    repo.add_package(newer)

    with pytest.raises(SolverProblemError) as exc:
        solver.solve()

    message = str(exc.value)
    assert message.count("parent (2) requires lib") == 1
    assert message.count("git+https://example.org/lib.git@main") == 2
    assert "parent (1) requires lib." in message
    assert "requires missing." in message
    assert "No version of lib on the index is available." in message
    assert "No version of missing is available." in message
    assert "|source|" not in message


def test_named_repository_failure_explains_the_source(
    package: ProjectPackage, solver: Solver
) -> None:
    package.add_dependency(get_dependency("lib", {"source": "repo", "version": "2"}))
    with pytest.raises(SolverProblemError) as exc:
        solver.solve()
    assert str(exc.value) == (
        "Version solving failed because these requirements conflict:\n"
        "  - root requires lib (2) from repo.\n"
        "  - No version of lib in repo matches 2."
    )


@pytest.mark.parametrize("constraint", ["*", "2.0"])
@pytest.mark.parametrize("broken_index_release", [False, True])
def test_later_path_introduces_git_before_index_lookup_fails(
    package: ProjectPackage,
    repo: Repository,
    solver: Solver,
    git: Package,
    constraint: str,
    broken_index_release: bool,
) -> None:
    package.add_dependency(get_dependency("a", {"platform": "linux"}))
    package.add_dependency(get_dependency("b"))
    package.add_dependency(
        get_dependency("lib", {"platform": "win32", "version": constraint})
    )
    a = get_package("a", "1")
    dep = git_requirement()
    dep.marker = "sys_platform == 'win32'"
    a.add_dependency(dep)
    b = get_package("b", "1")
    b.add_dependency(get_dependency("a", {"version": "<2", "platform": "win32"}))
    repo.add_package(a)
    repo.add_package(b)
    if broken_index_release:
        index = get_package("lib", "2.0")
        index.add_dependency(get_dependency("missing"))
        repo.add_package(index)

    assert solver.solve().get_solved_packages().keys() == {a, b, git}


def test_missing_index_package_does_not_trigger_an_unrelated_git_fetch(
    package: ProjectPackage, repo: Repository, solver: Solver, mocker: MockerFixture
) -> None:
    package.add_dependency(get_dependency("a", {"platform": "linux"}))
    package.add_dependency(get_dependency("z"))
    a = get_package("a", "1")
    dep = git_requirement()
    dep.marker = "sys_platform == 'win32'"
    a.add_dependency(dep)
    older = get_package("z", "1")
    newer = get_package("z", "2")
    newer.add_dependency(get_dependency("a", {"platform": "win32"}))
    newer.add_dependency(get_dependency("missing"))
    for candidate in (a, older, newer):
        repo.add_package(candidate)
    fetch = mocker.patch.object(
        solver.provider, "_search_for_vcs", side_effect=AssertionError
    )

    assert solver.solve().get_solved_packages().keys() == {a, older}
    fetch.assert_not_called()


def test_an_already_known_requirement_does_not_hide_a_later_source(
    package: ProjectPackage, repo: Repository, solver: Solver, git: Package
) -> None:
    z = get_package("z", "2")
    for name, dep in (("a", get_dependency("lib")), ("b", git_requirement())):
        package.add_dependency(get_dependency(name, {"platform": "linux"}))
        parent = get_package(name, "1")
        dep.marker = "sys_platform == 'win32'"
        parent.add_dependency(dep)
        repo.add_package(parent)
        z.add_dependency(get_dependency(name, {"platform": "win32"}))
    repo.add_package(z)
    repo.add_package(get_package("z", "1"))
    package.add_dependency(get_dependency("z"))
    package.add_dependency(get_dependency("lib", {"platform": "win32"}))

    solved = solver.solve().get_solved_packages()
    assert git in solved
    assert z in solved


@pytest.mark.parametrize("versions", [("1",), ("1", "2")])
def test_later_requirement_cannot_change_a_decided_build(
    package: ProjectPackage, repo: Repository, solver: Solver, versions: tuple[str, ...]
) -> None:
    package.add_dependency(get_dependency("parent", {"source": "repo"}))
    package.add_dependency(get_dependency("lib"))
    for version in versions:
        parent = Package(
            "parent", version, source_type="legacy", source_reference="repo"
        )
        parent.add_dependency(get_dependency("lib", "1+cpu"))
        repo.add_package(parent)
    repo.add_package(get_package("lib", "1"))

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_reject_git_but_not_the_same_index_version(
    package: ProjectPackage, repo: Repository, solver: Solver, git: Package
) -> None:
    package.add_dependency(get_dependency("parent"))
    newer = get_package("parent", "2.0")
    older = get_package("parent", "1.0")
    newer.add_dependency(git_requirement())
    older.add_dependency(get_dependency("lib"))
    git.add_dependency(get_dependency("missing"))
    index = get_package("lib", "2.0")
    for candidate in (newer, older, index):
        repo.add_package(candidate)

    assert solver.solve().get_solved_packages().keys() == {older, index}


def test_learned_requirement_does_not_restore_a_rejected_git_source(
    package: ProjectPackage, repo: Repository, solver: Solver, mocker: MockerFixture
) -> None:
    package.python_versions = ">=3.10,<3.13"
    package.add_dependency(get_dependency("d", {"python": ">=3.12"}))
    package.add_dependency(get_dependency("a"))
    url = "https://example.org/e.git"
    git = Package(
        "e",
        "1",
        source_type="git",
        source_url=url,
        source_reference="main",
        source_resolved_reference="abc",
    )
    git.python_versions = "<3.12"
    mocker.patch.object(
        solver.provider, "_search_for_vcs", side_effect=lambda _: git.clone()
    )
    # Both versions of d imply e[x] 1, but only the path through
    # f 2 requires Git. The learned version constraint must not imply Git.
    for name, version, dependencies in (
        ("a", "1", [get_dependency("c", ">=2")]),
        (
            "a",
            "4",
            [
                get_dependency(
                    "e", {"version": ">=2", "markers": "python_version < '3.12'"}
                )
            ],
        ),
        ("c", "1", [get_dependency("f", ">=2")]),
        ("d", "1", [get_dependency("f", ">=2")]),
        (
            "d",
            "3",
            [
                get_dependency("f"),
                get_dependency("e", {"version": "1", "extras": ["x"]}),
            ],
        ),
        ("e", "1", []),
        ("e", "2", [get_dependency("f")]),
        ("f", "1", []),
        ("f", "2", [VCSDependency("e", "git", url, branch="main", extras=["x"])]),
    ):
        candidate = get_package(name, version)
        for dependency in dependencies:
            candidate.add_dependency(dependency)
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert git not in solved
    assert get_package("e", "1") in solved


@pytest.mark.parametrize("missing", [None, "index-child", "git-child"])
def test_same_version_extra_uses_the_selected_source(
    package: ProjectPackage,
    repo: Repository,
    solver: Solver,
    git: Package,
    missing: str | None,
) -> None:
    package.add_dependency(get_dependency("parent"))
    package.add_dependency(get_dependency("lib", {"extras": ["x"]}))
    parent = get_package("parent", "1.0")
    parent.add_dependency(git_requirement())
    index = get_package("lib", "2.0")
    add_extra(index, "index-child")
    add_extra(git, "git-child")
    child = get_package("git-child", "1.0")
    for candidate in (parent, index, get_package("index-child", "1.0"), child):
        if candidate.name != missing:
            repo.add_package(candidate)

    if missing == "git-child":
        with pytest.raises(SolverProblemError):
            solver.solve()
        return
    solved = solver.solve().get_solved_packages()
    assert solved.keys() == {parent, git, child}
    assert [d.name for d in next(p for p in solved if p == git).requires] == [
        "git-child"
    ]


def test_discarding_a_parent_removes_its_source_and_extra_dependencies(
    package: ProjectPackage, repo: Repository, solver: Solver, git: Package
) -> None:
    package.add_dependency(get_dependency("parent"))
    package.add_dependency(get_dependency("lib", {"extras": ["x"]}))
    older = get_package("parent", "1.0")
    newer = get_package("parent", "2.0")
    newer.add_dependency(git_requirement())
    index = get_package("lib", "2.0")
    add_extra(index, "index-child")
    add_extra(git, "missing")
    child = get_package("index-child", "1.0")
    for candidate in (newer, older, index, child):
        repo.add_package(candidate)

    assert solver.solve().get_solved_packages().keys() == {older, index, child}


def test_no_index_candidates_does_not_rule_out_git(
    package: ProjectPackage, repo: Repository, solver: Solver, git: Package
) -> None:
    package.add_dependency(get_dependency("parent"))
    newer = get_package("parent", "2.0")
    older = get_package("parent", "1.0")
    newer.add_dependency(get_dependency("lib"))
    older.add_dependency(git_requirement())
    repo.add_package(newer)
    repo.add_package(older)

    assert solver.solve().get_solved_packages().keys() == {older, git}


def test_locked_origin_without_a_requester_is_not_an_index_candidate(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    git: Package,
) -> None:
    package.add_dependency(get_dependency("lib"))
    index = get_package("lib", "2.0")
    repo.add_package(index)
    solver = Solver(package, pool, [], [git], io)
    assert solver.solve().get_solved_packages().keys() == {index}


@pytest.mark.parametrize("missing_from", ["parent", "git"])
def test_rejected_parent_does_not_authorize_git(
    package: ProjectPackage,
    repo: Repository,
    solver: Solver,
    git: Package,
    mocker: MockerFixture,
    missing_from: str,
) -> None:
    package.add_dependency(get_dependency("parent"))
    newer = get_package("parent", "2.0")
    newer.add_dependency(git_requirement())
    (newer if missing_from == "parent" else git).add_dependency(
        get_dependency("missing")
    )
    older = get_package("parent", "1.0")
    older.add_dependency(get_dependency("lib"))
    for candidate in (newer, older):
        repo.add_package(candidate)
    for name in ("x", "y", "z"):
        package.add_dependency(get_dependency(name))
        for version in ("1", "2", "3"):
            repo.add_package(get_package(name, version))

    complete = mocker.spy(solver.provider, "complete_package")
    with pytest.raises(SolverProblemError):
        solver.solve()
    assert any(call.args[0].package == newer for call in complete.call_args_list)
    assert not any(
        call.args[0].package.name in {"x", "y", "z"}
        and call.args[0].package.version.text != "3"
        for call in complete.call_args_list
    )


def test_missing_package_does_not_wait_for_unrelated_choices(
    package: ProjectPackage, repo: Repository, solver: Solver, mocker: MockerFixture
) -> None:
    package.add_dependency(get_dependency("parent"))
    package.add_dependency(get_dependency("unrelated"))
    newer = get_package("parent", "2")
    newer.add_dependency(get_dependency("missing", "<2"))
    older = get_package("parent", "1")
    for candidate in (
        newer,
        older,
        get_package("unrelated", "1"),
        get_package("unrelated", "2"),
    ):
        repo.add_package(candidate)

    complete = mocker.spy(solver.provider, "complete_package")
    solved = solver.solve().get_solved_packages()

    assert older in solved
    assert (
        sum(
            call.args[0].package.name == "unrelated" for call in complete.call_args_list
        )
        == 1
    )


def test_source_from_another_branch_does_not_exhaust_unrelated_versions(
    package: ProjectPackage,
    repo: Repository,
    solver: Solver,
    git: Package,
    mocker: MockerFixture,
) -> None:
    for version, op in (("1", "=="), ("2", "!=")):
        package.add_dependency(
            get_dependency(
                "gate", {"version": version, "markers": f"sys_platform {op} 'win32'"}
            )
        )
        gate = get_package("gate", version)
        gate.add_dependency(
            git_requirement() if version == "1" else get_dependency("lib")
        )
        repo.add_package(gate)
    for name in ("x", "y"):
        package.add_dependency(get_dependency(name))
        for version in ("1", "2", "3"):
            repo.add_package(get_package(name, version))

    complete = mocker.spy(solver.provider, "complete_package")
    with pytest.raises(SolverProblemError):
        solver.solve()

    assert any(call.args[0].package == git for call in complete.call_args_list)
    assert not any(
        call.args[0].package.name in {"x", "y"}
        and call.args[0].package.version.text != "3"
        for call in complete.call_args_list
    )
