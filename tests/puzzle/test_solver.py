from __future__ import annotations

import itertools
import re
import shutil
import sys

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal

import pytest

from cleo.io.buffered_io import BufferedIO
from packaging.utils import canonicalize_name
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.dependency_group import MAIN_GROUP
from poetry.core.packages.dependency_group import DependencyGroup
from poetry.core.packages.package import Package
from poetry.core.packages.vcs_dependency import VCSDependency
from poetry.core.version.markers import parse_marker

from poetry.factory import Factory
from poetry.inspection.info import PackageInfo
from poetry.installation.operations import Update
from poetry.packages import DependencyPackage
from poetry.packages.locker import Locker
from poetry.puzzle import Solver
from poetry.puzzle.exceptions import SolverProblemError
from poetry.puzzle.provider import IncompatibleConstraintsError
from poetry.repositories.repository import Repository
from poetry.repositories.repository_pool import Priority
from poetry.repositories.repository_pool import RepositoryPool
from poetry.utils.env import MockEnv
from tests.helpers import MOCK_DEFAULT_GIT_REVISION
from tests.helpers import get_dependency
from tests.helpers import get_marker_structure
from tests.helpers import get_package


if TYPE_CHECKING:
    from collections.abc import Iterable

    import responses

    from cleo.io.null_io import NullIO
    from poetry.core.packages.project_package import ProjectPackage
    from poetry.core.version.markers import BaseMarker
    from pytest_mock import MockerFixture

    from poetry.installation.operations.operation import Operation
    from poetry.puzzle.provider import Provider
    from poetry.puzzle.transaction import Transaction
    from poetry.repositories.legacy_repository import LegacyRepository
    from poetry.repositories.pypi_repository import PyPiRepository
    from tests.types import FixtureDirGetter
    from tests.types import PackageFactory

DEFAULT_SOURCE_REF = (
    VCSDependency("poetry", "git", "git@github.com:python-poetry/poetry.git").branch
    or "HEAD"
)


@pytest.fixture
def legacy_repository(legacy_repository_html: LegacyRepository) -> LegacyRepository:
    """
    Override fixture to only test with the html version of the legacy repository
    because the json version has the same packages as the PyPI repository and thus
    cause different results in the tests that rely on differences.
    """
    return legacy_repository_html


def set_package_python_versions(provider: Provider, python_versions: str) -> None:
    provider._package.python_versions = python_versions
    provider._python_constraint = provider._package.python_constraint


def check_solver_result(
    transaction: Transaction,
    expected: list[dict[str, Any]],
    synchronize: bool = False,
) -> list[Operation]:
    for e in expected:
        if "skipped" not in e:
            e["skipped"] = False

    result = []
    ops = transaction.calculate_operations(synchronize=synchronize)
    for op in ops:
        if op.job_type == "update":
            assert isinstance(op, Update)
            result.append(
                {
                    "job": "update",
                    "from": op.initial_package,
                    "to": op.target_package,
                    "skipped": op.skipped,
                }
            )
        else:
            job = "install"
            if op.job_type == "uninstall":
                job = "remove"

            result.append({"job": job, "package": op.package, "skipped": op.skipped})

    assert result == expected

    return ops


def test_solver_install_single(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    repo.add_package(package_a)

    transaction = solver.solve([get_dependency("A").name])

    check_solver_result(transaction, [{"job": "install", "package": package_a}])


def test_solver_local_version_variant_does_not_leak_dependencies(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    mocker: MockerFixture,
) -> None:
    """
    Regression test for the "orphan decision" bug, modelled on the reported
    `torch` / `torch+cpu` failure (`KeyError: Package('triton', '3.7.1')`).

    The explicit source serves two builds of the same base version: "2.12.1+cpu",
    which needs no "triton", and a plain "2.12.1" (the macOS wheel), whose
    metadata does. The "setuptools" conflict makes the solver record the
    incompatibilities of both builds before it settles on "2.12.1+cpu" -- which
    *satisfies* the term "torch (==2.12.1)", because a local version segment is
    ignored by "==". The discarded build's incompatibilities therefore keep
    deriving "triton", leaving it behind as a decision that no package in the
    solution requires.

    The solver now drops such orphan decisions instead of raising a KeyError.
    Note that this only treats the symptom: "triton" is still resolved and
    completed for nothing, and the leak still causes false resolution failures
    (see the xfail-ed tests below).
    """

    def torchcpu_build(version: str) -> Package:
        return Package(
            "torch", version, source_type="legacy", source_reference="torchcpu"
        )

    package.add_dependency(
        Factory.create_dependency(
            "torch", {"version": "==2.12.1", "source": "torchcpu"}
        )
    )
    # Both torch builds cap setuptools at <82 while the project itself accepts
    # any version and the lock prefers 83.0.0. Resolving that conflict is what
    # makes the solver record the incompatibilities of both builds before it
    # decides on one of them.
    package.add_dependency(Factory.create_dependency("setuptools", "*"))

    torchcpu = Repository("torchcpu")
    pool.add_repository(torchcpu, priority=Priority.EXPLICIT)

    torch_cpu = torchcpu_build("2.12.1+cpu")
    torch_cpu.add_dependency(Factory.create_dependency("setuptools", "<82"))
    torchcpu.add_package(torch_cpu)

    # The same index also serves a plain 2.12.1 wheel, which does need triton.
    torch_plain = torchcpu_build("2.12.1")
    torch_plain.add_dependency(Factory.create_dependency("setuptools", "<82"))
    torch_plain.add_dependency(Factory.create_dependency("triton", "==3.7.1"))
    torchcpu.add_package(torch_plain)

    repo.add_package(get_package("triton", "3.7.1"))
    setuptools_81 = get_package("setuptools", "81.0.0")
    repo.add_package(setuptools_81)
    setuptools_83 = get_package("setuptools", "83.0.0")
    repo.add_package(setuptools_83)

    solver = Solver(package, pool, [], [setuptools_83], io)

    complete_package_spy = mocker.spy(solver._provider, "complete_package")
    transaction = solver.solve()

    # Notably no triton: it is only required by the discarded plain build.
    check_solver_result(
        transaction,
        [
            {"job": "install", "package": setuptools_81},
            {"job": "install", "package": torch_cpu},
        ],
    )

    # The assertion below isn't the point of this test, but pins down the
    # resolution order the reproduction depends on. Which build is completed
    # first matters: the bug only occurs because the plain 2.12.1 build is
    # completed -- recording its triton incompatibility -- while a *different*
    # build satisfying the same "torch (==2.12.1)" term is what gets decided.
    # If the solver ever settled on 2.12.1 instead, triton would be a genuine
    # dependency and this test would silently stop covering the bug.
    assert [
        (call.args[0].package.name, str(call.args[0].package.version))
        for call in complete_package_spy.mock_calls
    ] == [
        ("root", "1.0"),
        # locked, so preferred and decided first
        ("setuptools", "83.0.0"),
        # the highest torch candidate, rejected over `setuptools (<82)`
        ("torch", "2.12.1+cpu"),
        # the next candidate; its `triton` incompatibility is recorded here
        ("torch", "2.12.1"),
        # backtracking settles the setuptools conflict...
        ("setuptools", "81.0.0"),
        # ...and 2.12.1+cpu is decided after all, inheriting the
        # incompatibility recorded for 2.12.1 above, which derives...
        ("torch", "2.12.1+cpu"),
        # ...this orphan, which nothing in the solution actually requires.
        ("triton", "3.7.1"),
    ]


@pytest.mark.xfail(
    reason=(
        "The dependencies of a plain release leak onto its local variants,"
        " because `==2.12.1` also matches `2.12.1+cpu`. Only the resulting"
        " orphan decisions are handled, not the leak itself."
    ),
    strict=True,
)
def test_solver_local_version_variant_is_not_wrongly_excluded(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
) -> None:
    """
    The second symptom of the same leak: a *false* resolution failure.

    This is the setup of
    ``test_solver_local_version_variant_does_not_leak_dependencies`` with one
    change: the "triton" that the plain 2.12.1 build requires exists in no
    repository. The "2.12.1+cpu" build needs no triton and satisfies
    "torch (==2.12.1)", so the solver should settle on it and succeed.

    It does select it, but then the incompatibility recorded for the plain
    build leaks onto it exactly as in the test above -- only here the leaked
    requirement is unsatisfiable, so instead of an orphan decision it takes the
    whole resolution down::

        selecting torch (2.12.1+cpu)
        derived: triton (==3.7.1)
        fact: no versions of triton match 3.7.1
        conflict: torch (2.12.1) depends on triton (==3.7.1)
        ! thus: torch is forbidden

    Unlike an orphan decision, this cannot be repaired when aggregating the
    solved packages, because resolution has already failed by then. A fix has
    to stop the incompatibilities recorded for one build from applying to a
    sibling build of the same base version.
    """

    def torchcpu_build(version: str) -> Package:
        return Package(
            "torch", version, source_type="legacy", source_reference="torchcpu"
        )

    package.add_dependency(
        Factory.create_dependency(
            "torch", {"version": "==2.12.1", "source": "torchcpu"}
        )
    )
    package.add_dependency(Factory.create_dependency("setuptools", "*"))

    torchcpu = Repository("torchcpu")
    pool.add_repository(torchcpu, priority=Priority.EXPLICIT)

    torch_cpu = torchcpu_build("2.12.1+cpu")
    torch_cpu.add_dependency(Factory.create_dependency("setuptools", "<82"))
    torchcpu.add_package(torch_cpu)

    torch_plain = torchcpu_build("2.12.1")
    torch_plain.add_dependency(Factory.create_dependency("setuptools", "<82"))
    torch_plain.add_dependency(Factory.create_dependency("triton", "==3.7.1"))
    torchcpu.add_package(torch_plain)

    # Note: no triton in any repository, so the plain build is not installable.
    setuptools_81 = get_package("setuptools", "81.0.0")
    repo.add_package(setuptools_81)
    setuptools_83 = get_package("setuptools", "83.0.0")
    repo.add_package(setuptools_83)

    solver = Solver(package, pool, [], [setuptools_83], io)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": setuptools_81},
            {"job": "install", "package": torch_cpu},
        ],
    )


@pytest.mark.xfail(
    reason=(
        "The dependencies of a plain release leak onto its local variants,"
        " because `==2.12.1` also matches `2.12.1+cpu`. Only the resulting"
        " orphan decisions are handled, not the leak itself."
    ),
    strict=True,
)
def test_solver_local_version_variant_is_not_wrongly_excluded_via_stale_lock(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
) -> None:
    """
    A false resolution failure from the same leak, reached by a different
    route: here it is a *cap* rather than a missing package that leaks.

    The plain 2.12.1 build caps ``setuptools (<82)`` while the root asks for
    ``>=83``; the 2.12.1+cpu build caps nothing and satisfies ``==2.12.1``, so
    the answer is setuptools 83.0.0 with torch 2.12.1+cpu. Because the plain
    build's requirement is attributed to the whole ``==2.12.1`` term, the
    2.12.1+cpu build is excluded along with it and resolution fails::

        conflict: torch (2.12.1) depends on setuptools (<82)
        ! which is caused by "root depends on torch (==2.12.1)"
        ! thus: setuptools is required

    This needs the stale lock below to reproduce: the plain build's
    incompatibility has to be recorded while 2.12.1+cpu is still a live
    candidate, and the locked plain build is preferred and completed first.
    Without the lock the solver reaches 2.12.1+cpu first and never records the
    conflicting term.
    """

    def torchcpu_build(version: str) -> Package:
        return Package(
            "torch", version, source_type="legacy", source_reference="torchcpu"
        )

    package.add_dependency(
        Factory.create_dependency(
            "torch", {"version": "==2.12.1", "source": "torchcpu"}
        )
    )
    package.add_dependency(Factory.create_dependency("setuptools", ">=83"))

    torchcpu = Repository("torchcpu")
    pool.add_repository(torchcpu, priority=Priority.EXPLICIT)

    # The +cpu build caps nothing and needs no triton.
    torch_cpu = torchcpu_build("2.12.1+cpu")
    torchcpu.add_package(torch_cpu)

    torch_plain = torchcpu_build("2.12.1")
    torch_plain.add_dependency(Factory.create_dependency("setuptools", "<82"))
    torch_plain.add_dependency(Factory.create_dependency("triton", "==3.7.1"))
    torchcpu.add_package(torch_plain)

    repo.add_package(get_package("triton", "3.7.1"))
    repo.add_package(get_package("setuptools", "81.0.0"))
    setuptools_83 = get_package("setuptools", "83.0.0")
    repo.add_package(setuptools_83)

    # A stale lock pinning the *plain* build, so it is preferred and completed
    # before 2.12.1+cpu is ever considered.
    locked = [torchcpu_build("2.12.1"), setuptools_83]

    solver = Solver(package, pool, [], locked, io)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": setuptools_83},
            {"job": "install", "package": torch_cpu},
        ],
    )


def test_solver_remove_if_no_longer_locked(
    package: ProjectPackage, pool: RepositoryPool, io: NullIO
) -> None:
    package_a = get_package("A", "1.0")

    solver = Solver(package, pool, [package_a], [package_a], io)
    transaction = solver.solve()

    check_solver_result(transaction, [{"job": "remove", "package": package_a}])


def test_remove_non_installed(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package_a = get_package("A", "1.0")
    repo.add_package(package_a)

    solver = Solver(package, pool, [], [package_a], io)
    transaction = solver.solve([])

    check_solver_result(transaction, [])


def test_install_non_existing_package_fail(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("B", "1"))

    package_a = get_package("A", "1.0")
    repo.add_package(package_a)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_install_unpublished_package_fails(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package.add_dependency(Factory.create_dependency("B", "1"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1")
    package_b.add_dependency(Factory.create_dependency("A", "1.0"))

    repo.add_package(package_a)

    # Even though B is installed, it is unpublished and cannot be used during solving.
    solver = Solver(package, pool, [package_b], [], io)
    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_with_deps(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    new_package_b = get_package("B", "1.1")

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(new_package_b)

    package_a.add_dependency(get_dependency("B", "<1.1"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_install_honours_not_equal(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    new_package_b11 = get_package("B", "1.1")
    new_package_b12 = get_package("B", "1.2")
    new_package_b13 = get_package("B", "1.3")

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(new_package_b11)
    repo.add_package(new_package_b12)
    repo.add_package(new_package_b13)

    package_a.add_dependency(get_dependency("B", "<=1.3,!=1.3,!=1.2"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": new_package_b11},
            {"job": "install", "package": package_a},
        ],
    )


def test_install_with_deps_in_order(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))
    package.add_dependency(Factory.create_dependency("C", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    package_b.add_dependency(get_dependency("A", ">=1.0"))
    package_b.add_dependency(get_dependency("C", ">=1.0"))

    package_c.add_dependency(get_dependency("A", ">=1.0"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_b},
        ],
    )


def test_install_installed(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    repo.add_package(package_a)

    solver = Solver(package, pool, [package_a], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction, [{"job": "install", "package": package_a, "skipped": True}]
    )


def test_update_installed(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    new_package_a = get_package("A", "1.1")
    repo.add_package(package_a)
    repo.add_package(new_package_a)

    solver = Solver(package, pool, [get_package("A", "1.0")], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction, [{"job": "update", "from": package_a, "to": new_package_a}]
    )


def test_update_with_use_latest(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a = get_package("A", "1.0")
    new_package_a = get_package("A", "1.1")
    package_b = get_package("B", "1.0")
    new_package_b = get_package("B", "1.1")
    repo.add_package(package_a)
    repo.add_package(new_package_a)
    repo.add_package(package_b)
    repo.add_package(new_package_b)

    installed = [get_package("A", "1.0")]
    locked = [package_a, package_b]

    solver = Solver(package, pool, installed, locked, io)
    transaction = solver.solve(use_latest=[package_b.name])

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a, "skipped": True},
            {"job": "install", "package": new_package_b},
        ],
    )


def test_solver_sets_groups(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*", groups=["dev"]))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_b.add_dependency(Factory.create_dependency("C", "~1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    _ = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_respects_root_package_python_versions(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~3.4")
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_b.python_versions = "^3.3"
    package_c = get_package("C", "1.0")
    package_c.python_versions = "^3.4"
    package_c11 = get_package("C", "1.1")
    package_c11.python_versions = "^3.6"
    package_b.add_dependency(Factory.create_dependency("C", "^1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_c11)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )


@pytest.mark.parametrize("a_first", [False, True])
@pytest.mark.parametrize(
    ("supported", "first_marker", "later_marker"),
    [
        ("<3.12", 'python_version < "3.12"', 'python_version >= "3.12"'),
        (
            "<3.12",
            'python_version < "3.12"',
            'python_version >= "3.12" and sys_platform == "win32"',
        ),
        (
            "==3.10",
            'python_full_version == "3.10.0"',
            'python_full_version >= "3.10.1"',
        ),
    ],
)
def test_solver_rechecks_python_support_when_another_path_requires_a_package(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    a_first: bool,
    supported: str,
    first_marker: str,
    later_marker: str,
) -> None:
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(get_dependency("b"))
    package.add_dependency(
        get_dependency("a", {"version": "2.0", "markers": first_marker})
    )

    a1 = get_package("a", "1.0")
    a2 = get_package("a", "2.0")
    a2.python_versions = supported
    repo.add_package(a1)
    repo.add_package(a2)

    # With one candidate b is selected first, otherwise the pinned a is.
    for version in ("1.0", "2.0") if a_first else ("1.0",):
        b = get_package("b", version)
        b.add_dependency(get_dependency("a", {"markers": later_marker}))
        repo.add_package(b)

    solved = solver.solve().get_solved_packages()
    assert solved[a1].markers[MAIN_GROUP] == parse_marker(later_marker)
    assert solved[a2].markers[MAIN_GROUP] == parse_marker(first_marker)


def test_solver_reconsiders_python_support_before_splitting(
    solver: Solver, repo: Repository, package: ProjectPackage, mocker: MockerFixture
) -> None:
    """A later path rules out every release of a except 1.0."""
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(get_dependency("a", {"python": "<3.12"}))
    package.add_dependency(get_dependency("b"))
    a1 = get_package("a", "1.0")
    for candidate in (a1, get_package("leaf", "1.0")):
        repo.add_package(candidate)
    versions = range(2, 12)
    for i in versions:
        candidate = get_package("a", f"{i}.0")
        candidate.python_versions = "<3.12"
        # The upper bound makes the solver select a before b.
        candidate.add_dependency(get_dependency("leaf", "<2"))
        repo.add_package(candidate)
    for version in ("1.0", "2.0"):
        b = get_package("b", version)
        b.add_dependency(get_dependency("a", {"python": ">=3.12"}))
        repo.add_package(b)

    complete = mocker.spy(solver.provider, "complete_package")
    solved = solver.solve().get_solved_packages()

    assert solved[a1].markers[MAIN_GROUP].is_any()
    assert not solver._branches
    # Allow some backtracking, but not a fresh search for each rejected release.
    attempts = sum(c.args[0].package.name == "a" for c in complete.call_args_list)
    assert attempts <= 2 * (len(versions) + 1)


@pytest.mark.parametrize("supported", [">=3.12", ">=3.13"])
def test_solver_requires_combined_python_support_to_cover_project(
    solver: Solver, repo: Repository, package: ProjectPackage, supported: str
) -> None:
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(get_dependency("a"))
    a1 = get_package("a", "1.0")
    a1.python_versions = "<3.12"
    a2 = get_package("a", "2.0")
    a2.python_versions = supported
    repo.add_package(a1)
    repo.add_package(a2)

    if supported == ">=3.13":
        with pytest.raises(SolverProblemError):
            solver.solve()
        return

    solved = solver.solve().get_solved_packages()
    assert solved[a1].markers[MAIN_GROUP] == parse_marker("python_version < '3.12'")
    assert solved[a2].markers[MAIN_GROUP] == parse_marker("python_version >= '3.12'")


def test_solver_keeps_a_strict_python_bound_at_the_start_of_the_project_range(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """Within the project range, >3.11 excludes only the first Python release.

    Splitting at ==3.11.0 instead leaves a !=3.11.0 branch which >3.11
    does not cover: the two constraints disagree about post-releases.
    """
    set_package_python_versions(solver.provider, ">=3.11,<3.13")
    package.add_dependency(get_dependency("a"))
    a1, a2 = get_package("a", "1.0"), get_package("a", "2.0")
    a1.python_versions = ">3.11"
    a2.python_versions = "<3.12"
    repo.add_package(a1)
    repo.add_package(a2)

    solved = solver.solve().get_solved_packages()

    assert solved[a1].markers[MAIN_GROUP] == parse_marker(
        'python_full_version > "3.11.0"'
    )
    assert solved[a2].markers[MAIN_GROUP] == parse_marker(
        'python_full_version == "3.11.0"'
    )


def test_solver_does_not_round_python_prerelease_bounds(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "3.11.1")
    package.add_dependency(get_dependency("a"))
    a = get_package("a", "1.0")
    a.python_versions = "<=3.11.1rc2"
    repo.add_package(a)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_preserves_prerelease_suffix_when_splitting_python_support(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, ">=3.9,<3.13")
    package.add_dependency(get_dependency("a"))
    a1, a2 = get_package("a", "1.0"), get_package("a", "2.0")
    a1.python_versions = "<=3.11rc2"
    a2.python_versions = ">3.11rc2"
    repo.add_package(a1)
    repo.add_package(a2)

    solved = solver.solve().get_solved_packages()

    assert solved[a1].markers[MAIN_GROUP] == parse_marker(
        'python_full_version <= "3.11.0rc2"'
    )
    assert solved[a2].markers[MAIN_GROUP] == parse_marker(
        'python_full_version > "3.11.0rc2"'
    )


@pytest.mark.parametrize(
    ("first", "second", "patch"),
    [
        ("!=3.10", "<=3.10.0", 0),
        (">=3.9,!=3.10.1", "==3.10.1", 1),
        ("!=3.8,!=3.10.1", "==3.10.1", 1),
    ],
)
def test_solver_splits_python_support_at_a_single_patch_release(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    first: str,
    second: str,
    patch: int,
) -> None:
    set_package_python_versions(solver.provider, ">=3.9,<3.13")
    package.add_dependency(get_dependency("a"))
    a1, a2 = get_package("a", "1.0"), get_package("a", "2.0")
    a1.python_versions = first
    a2.python_versions = second
    for candidate in (a1, a2):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    for micro in range(3):
        env = {"python_version": "3.10", "python_full_version": f"3.10.{micro}"}
        assert [
            p for p, info in solved.items() if info.markers[MAIN_GROUP].validate(env)
        ] == [a2 if micro == patch else a1]


def test_solver_fails_if_mismatch_root_python_versions(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "^3.4")
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_b.python_versions = "^3.6"
    package_c = get_package("C", "1.0")
    package_c.python_versions = "~3.3"
    package_b.add_dependency(Factory.create_dependency("C", "~1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_ignores_python_restricted_if_mismatch_root_package_python_versions(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~3.8")
    package.add_dependency(
        Factory.create_dependency("A", {"version": "1.0", "python": "<3.8"})
    )
    package.add_dependency(
        Factory.create_dependency(
            "B", {"version": "1.0", "markers": "python_version < '3.8'"}
        )
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")

    repo.add_package(package_a)
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(transaction, [])


def test_solver_solves_optional_and_compatible_packages(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~3.4")
    package.extras = {canonicalize_name("foo"): [get_dependency("B")]}
    package.add_dependency(
        Factory.create_dependency("A", {"version": "*", "python": "^3.4"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "*", "optional": True})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_b.python_versions = "^3.3"
    package_c = get_package("C", "1.0")
    package_c.python_versions = "^3.4"
    package_b.add_dependency(Factory.create_dependency("C", "^1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_does_not_return_extras_if_not_requested(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")

    package_b.extras = {canonicalize_name("foo"): [get_dependency("C", "^1.0")]}

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_returns_extras_if_requested(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(
        Factory.create_dependency("B", {"version": "*", "extras": ["foo"]})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")

    dep = get_dependency("C", "^1.0", optional=True)
    dep.marker = parse_marker("extra == 'foo'")
    package_b.extras = {canonicalize_name("foo"): [dep]}
    package_b.add_dependency(dep)

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )

    assert ops[-1].package.marker.is_any()
    assert ops[0].package.marker.is_any()


@pytest.mark.parametrize("num_groups", [0, 1, 2])
def test_solver_returns_extras_if_requested_in_multiple_groups(
    solver: Solver, repo: Repository, package: ProjectPackage, num_groups: int
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))
    if num_groups:
        package.add_dependency(
            Factory.create_dependency(
                "B",
                {"version": "*", "extras": ["foo"]},
                groups=[f"group{i}" for i in range(num_groups)],
            )
        )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")

    dep = get_dependency("C", "^1.0", optional=True)
    dep.marker = parse_marker("extra == 'foo'")
    package_b.extras = {canonicalize_name("foo"): [dep]}
    package_b.add_dependency(dep)

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    expected = [
        {"job": "install", "package": package_a},
        {"job": "install", "package": package_b},
    ]
    if num_groups:
        expected = [{"job": "install", "package": package_c}, *expected]

    ops = check_solver_result(transaction, expected)

    assert ops[-1].package.marker.is_any()
    assert ops[0].package.marker.is_any()


@pytest.mark.parametrize(
    ("enabled_extras", "expected_packages"),
    [
        ([], ["a"]),
        (["all"], ["download-package", "install-package", "a"]),
        (["nested"], ["download-package", "install-package", "a"]),
        (["cyclic"], ["download-package", "install-package", "a"]),
        (["install", "download"], ["download-package", "install-package", "a"]),
        (["install"], ["install-package", "a"]),
        (["download"], ["download-package", "a"]),
        # test to ensure target extra dependencies with markers are respected
        (["py"], ["py310-package", "a"]),
    ],
)
@pytest.mark.parametrize("merge_extras", [True, False])
@pytest.mark.parametrize("top_level_dependency", [True, False])
def test_solver_resolves_self_referential_extras(
    enabled_extras: list[str],
    expected_packages: list[Literal["a", "b", "download-package", "install-package"]],
    top_level_dependency: bool,
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    create_package: PackageFactory,
    merge_extras: bool,
) -> None:
    dependency = (
        create_package(
            "A",
            str(package.version),
            extras={
                "download": ["download-package"],
                "download2": ["download-package"],  # same package as download
                "install": ["install-package"],
                "py38": ["py38-package ; python_version == '3.8'"],
                "py310": ["py310-package ; python_version > '3.8'"],
                "all": ["a[download,download2,install]"],
                "py": ["a[py38,py310]"],
                "nested": ["a[all]"],
                "cyclic": ["a[cyclic2]", "download-package"],
                "cyclic2": ["a[cyclic]", "install-package"],
            },
            merge_extras=merge_extras,
        )
        .to_dependency()
        .with_features(enabled_extras)
    )

    if not top_level_dependency:
        dependency = create_package(
            "B", "1.0", dependencies=[dependency]
        ).to_dependency()
        # we do not use append() here to avoid flaky tests
        expected_packages = [*expected_packages, "b"]

    package.add_dependency(dependency)

    # Solving the dependency graph
    with solver.use_environment(MockEnv((3, 10, 0))):
        transaction = solver.solve()

    # Verifying the results
    check_solver_result(
        transaction,
        [
            {"job": "install", "package": repo.package(name, package.version)}
            for name in expected_packages
        ],
    )


def test_solver_resolves_self_referential_extras_markers(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    create_package: PackageFactory,
) -> None:
    package.python_versions = ".".join([str(i) for i in sys.version_info[:3]])
    package.add_dependency(
        Factory.create_dependency("A", {"version": "*", "extras": ["all"]})
    )

    create_package(
        "A",
        str(package.version),
        extras={
            "download": ["download-package"],
            "install": ["install-package"],
            "all": ["a[download,install] ; python_version < '3.9'"],
        },
    )

    # Solving the dependency graph
    with solver.use_environment(MockEnv((3, 10, 0))):
        transaction = solver.solve()

    # Verifying the results
    check_solver_result(
        transaction,
        [
            {"job": "install", "package": repo.package(name, package.version)}
            # FIXME: At the time of writing this test case, the markers from self-ref extras are not
            #  correctly propagated into the dependency specs. For example, given this case,
            #  the package "install-package" should have a final marker of
            #  "extra == 'install' or extra == 'all' and python_version < '3.9'".
            #  Once fixed, this should only install package "a".
            for name in ["download-package", "install-package", "a"]
        ],
    )


@pytest.mark.parametrize("enabled_extra", ["one", "two", None])
def test_solver_returns_extras_only_requested(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    enabled_extra: str | None,
) -> None:
    extras = [enabled_extra] if enabled_extra is not None else []

    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(
        Factory.create_dependency("B", {"version": "*", "extras": extras})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c10 = get_package("C", "1.0")
    package_c20 = get_package("C", "2.0")

    dep10 = get_dependency("C", "1.0", optional=True)
    dep10._in_extras = [canonicalize_name("one")]
    dep10.marker = parse_marker("extra == 'one'")

    dep20 = get_dependency("C", "2.0", optional=True)
    dep20._in_extras = [canonicalize_name("two")]
    dep20.marker = parse_marker("extra == 'two'")

    package_b.extras = {
        canonicalize_name("one"): [dep10],
        canonicalize_name("two"): [dep20],
    }

    package_b.add_dependency(dep10)
    package_b.add_dependency(dep20)

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c10)
    repo.add_package(package_c20)

    transaction = solver.solve()

    expected = [
        {"job": "install", "package": package_a},
        {"job": "install", "package": package_b},
    ]

    if enabled_extra is not None:
        expected.insert(
            0,
            {
                "job": "install",
                "package": package_c10 if enabled_extra == "one" else package_c20,
            },
        )

    ops = check_solver_result(
        transaction,
        expected,
    )

    assert ops[-1].package.marker.is_any()
    assert ops[0].package.marker.is_any()


@pytest.mark.parametrize("enabled_extra", ["one", "two", None])
def test_solver_returns_extras_when_multiple_extras_use_same_dependency(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    enabled_extra: bool | None,
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")

    dep = get_dependency("C", "*", optional=True)
    dep._in_extras = [canonicalize_name("one"), canonicalize_name("two")]

    package_b.extras = {
        canonicalize_name("one"): [dep],
        canonicalize_name("two"): [dep],
    }

    package_b.add_dependency(dep)

    extras = [enabled_extra] if enabled_extra is not None else []
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "*", "extras": extras})
    )

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    expected = [
        {"job": "install", "package": package_b},
        {"job": "install", "package": package_a},
    ]

    if enabled_extra is not None:
        expected.insert(0, {"job": "install", "package": package_c})

    ops = check_solver_result(
        transaction,
        expected,
    )

    assert ops[-1].package.marker.is_any()
    assert ops[0].package.marker.is_any()


def test_solver_locks_all_extras_when_multiple_extras_require_same_dependency(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
) -> None:
    """
    - root depends on A[extra-b1] and C
    - C depends on A[extra-b2]
    - B is required by both extras
    -> the locked dependency A on B must have both extra markers
    """
    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")

    dep_b1 = get_dependency("B", "*", optional=True)
    dep_b1.marker = parse_marker("extra == 'extra-b1'")

    dep_b2 = get_dependency("B", "*", optional=True)
    dep_b2.marker = parse_marker("extra == 'extra-b2'")

    package_a.extras = {
        canonicalize_name("extra-b1"): [dep_b1],
        canonicalize_name("extra-b2"): [dep_b2],
    }
    package_a.add_dependency(dep_b1)
    package_a.add_dependency(dep_b2)

    package.add_dependency(
        get_dependency("A", {"version": "*", "extras": ["extra-b1"]})
    )
    package.add_dependency(get_dependency("C", "*"))
    package_c.add_dependency(
        get_dependency("A", {"version": "*", "extras": ["extra-b2"]})
    )

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    expected = [
        {"job": "install", "package": package_b},
        {"job": "install", "package": package_a},
        {"job": "install", "package": package_c},
    ]

    ops = check_solver_result(transaction, expected)
    locked_a_requires = ops[1].package.requires
    assert len(locked_a_requires) == 2
    assert {str(r.marker) for r in locked_a_requires} == {
        'extra == "extra-b1"',
        'extra == "extra-b2"',
    }


@pytest.mark.parametrize("enabled_extra", ["one", "two", None])
def test_solver_returns_extras_only_requested_nested(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    enabled_extra: str | None,
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c10 = get_package("C", "1.0")
    package_c20 = get_package("C", "2.0")

    dep10 = get_dependency("C", "1.0", optional=True)
    dep10._in_extras = [canonicalize_name("one")]
    dep10.marker = parse_marker("extra == 'one'")

    dep20 = get_dependency("C", "2.0", optional=True)
    dep20._in_extras = [canonicalize_name("two")]
    dep20.marker = parse_marker("extra == 'two'")

    package_b.extras = {
        canonicalize_name("one"): [dep10],
        canonicalize_name("two"): [dep20],
    }

    package_b.add_dependency(dep10)
    package_b.add_dependency(dep20)

    extras = [enabled_extra] if enabled_extra is not None else []
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "*", "extras": extras})
    )

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c10)
    repo.add_package(package_c20)

    transaction = solver.solve()

    expected = [
        {"job": "install", "package": package_b},
        {"job": "install", "package": package_a},
    ]

    if enabled_extra is not None:
        expected.insert(
            0,
            {
                "job": "install",
                "package": package_c10 if enabled_extra == "one" else package_c20,
            },
        )

    ops = check_solver_result(transaction, expected)

    assert ops[-1].package.marker.is_any()
    assert ops[0].package.marker.is_any()


def test_solver_finds_extras_next_to_non_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    # Root depends on A[foo]
    package.add_dependency(
        Factory.create_dependency("A", {"version": "*", "extras": ["foo"]})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_d = get_package("D", "1.0")

    # A depends on B; A[foo] depends on B[bar].
    package_a.add_dependency(Factory.create_dependency("B", "*"))
    package_a.add_dependency(
        Factory.create_dependency(
            "B", {"version": "*", "extras": ["bar"], "markers": "extra == 'foo'"}
        )
    )
    package_a.extras = {canonicalize_name("foo"): [get_dependency("B", "*")]}

    # B depends on C; B[bar] depends on D.
    package_b.add_dependency(Factory.create_dependency("C", "*"))
    package_b.add_dependency(
        Factory.create_dependency("D", {"version": "*", "markers": 'extra == "bar"'})
    )
    package_b.extras = {canonicalize_name("bar"): [get_dependency("D", "*")]}

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_merge_extras_into_base_package_multiple_repos_fixes_5727(
    solver: Solver, repo: Repository, pool: RepositoryPool, package: ProjectPackage
) -> None:
    package.add_dependency(
        Factory.create_dependency("A", {"version": "*", "source": "legacy"})
    )
    package.add_dependency(Factory.create_dependency("B", {"version": "*"}))

    package_a = get_package("A", "1.0")
    package_a.extras = {canonicalize_name("foo"): []}

    repo.add_package(package_a)

    package_b = Package("B", "1.0", source_type="legacy")
    package_b.add_dependency(package_a.with_features(["foo"]).to_dependency())

    package_a = Package("A", "1.0", source_type="legacy", source_reference="legacy")
    package_a.extras = {canonicalize_name("foo"): []}

    repo = Repository("legacy")
    repo.add_package(package_a)
    repo.add_package(package_b)

    pool.add_repository(repo)

    transaction = solver.solve()

    ops = transaction.calculate_operations(synchronize=True)

    assert len(ops[0].package.requires) == 0, "a should not require itself"


@pytest.mark.parametrize("extras_first", [True, False])
@pytest.mark.parametrize("other_extras", [[], ["bar"]])
def test_solver_does_not_restrict_base_package_of_package_with_extras(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    extras_first: bool,
    other_extras: list[str],
) -> None:
    """A[foo] always requires A, even if another requirement of A has a marker."""
    package_a = get_package("A", "1.0")
    package_a.extras = {canonicalize_name("foo"): [], canonicalize_name("bar"): []}
    repo.add_package(package_a)
    dependencies = [
        get_dependency("A", {"version": "*", "extras": ["foo"]}),
        get_dependency(
            "A",
            {
                "version": "*",
                "extras": other_extras,
                "markers": "sys_platform == 'win32'",
            },
        ),
    ]
    for dep in dependencies if extras_first else reversed(dependencies):
        package.add_dependency(dep)

    solved = solver.solve().get_solved_packages()

    assert solved[package_a].markers[MAIN_GROUP].is_any()


def test_solver_returns_extras_if_excluded_by_markers_without_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        Factory.create_dependency("A", {"version": "*", "extras": ["foo"]})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")

    # mandatory dependency with marker
    dep = get_dependency("B", "^1.0")
    dep.marker = parse_marker("sys_platform != 'linux'")
    package_a.add_dependency(dep)

    # optional dependency with same constraint and no marker except for extra
    dep = get_dependency("B", "^1.0", optional=True)
    dep.marker = parse_marker("extra == 'foo'")
    package_a.extras = {canonicalize_name("foo"): [dep]}
    package_a.add_dependency(dep)

    repo.add_package(package_a)
    repo.add_package(package_b)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )
    markers = [dep.marker for dep in ops[1].package.requires]
    for platform, extras, expected in (
        ("linux", set(), False),
        ("linux", {"foo"}, True),
        ("win32", set(), True),
    ):
        assert (
            any(
                marker.validate({"sys_platform": platform, "extra": extras})
                for marker in markers
            )
            == expected
        )


def test_solver_keeps_mandatory_dependency_that_is_also_in_an_extra(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    "a" requires "b" on win32, and with the extra "foo" on every platform.
    Without the extra, "b" must still be locked for win32.
    """
    package.add_dependency(get_dependency("a"))
    package.add_dependency(get_dependency("a", {"extras": ["foo"], "python": "<3.11"}))
    package_a = get_package("a", "1.0")
    package_a.add_dependency(get_dependency("b", {"platform": "win32"}))
    optional = get_dependency("b", {"markers": "extra == 'foo'"}, optional=True)
    package_a.extras = {canonicalize_name("foo"): [optional]}
    package_a.add_dependency(optional)
    package_b = get_package("b", "1.0")
    repo.add_package(package_a)
    repo.add_package(package_b)

    solved = solver.solve().get_solved_packages()

    marker = solved[package_b].markers[MAIN_GROUP]
    assert get_marker_structure(marker) == get_marker_structure(
        parse_marker("sys_platform == 'win32' or python_version < '3.11'")
    )


def test_solver_keeps_root_declarations_in_each_group(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    dev = canonicalize_name("dev")
    package.add_dependency(get_dependency("a", {"version": "1.0", "platform": "linux"}))
    package.add_dependency(
        Factory.create_dependency(
            "a", {"version": "1.0", "platform": "win32"}, groups=[dev]
        )
    )
    a = get_package("a", "1.0")
    repo.add_package(a)

    solved = solver.solve().get_solved_packages()
    assert solved[a].markers == {
        MAIN_GROUP: parse_marker("sys_platform == 'linux'"),
        dev: parse_marker("sys_platform == 'win32'"),
    }


def test_solver_returns_prereleases_if_requested(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))
    package.add_dependency(
        Factory.create_dependency("C", {"version": "*", "allow-prereleases": True})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_c_dev = get_package("C", "1.1-beta.1")

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_c_dev)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_c_dev},
        ],
    )


def test_solver_does_not_return_prereleases_if_not_requested(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))
    package.add_dependency(Factory.create_dependency("C", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_c_dev = get_package("C", "1.1-beta.1")

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_c_dev)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_c},
        ],
    )


def test_solver_sub_dependencies_with_requirements(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_d = get_package("D", "1.0")

    package_c.add_dependency(
        Factory.create_dependency("D", {"version": "^1.0", "python": "<4.0"})
    )
    package_a.add_dependency(Factory.create_dependency("C", "*"))
    package_b.add_dependency(Factory.create_dependency("D", "^1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )

    op = ops[1]
    assert op.package.marker.is_any()


def test_solver_sub_dependencies_with_requirements_complex(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        Factory.create_dependency("A", {"version": "^1.0", "python": "<5.0"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "<5.0"})
    )
    package.add_dependency(
        Factory.create_dependency("C", {"version": "^1.0", "python": "<4.0"})
    )

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_d = get_package("D", "1.0")
    package_e = get_package("E", "1.0")
    package_f = get_package("F", "1.0")

    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "<4.0"})
    )
    package_a.add_dependency(
        Factory.create_dependency("D", {"version": "^1.0", "python": "<4.0"})
    )
    package_b.add_dependency(
        Factory.create_dependency("E", {"version": "^1.0", "platform": "win32"})
    )
    package_b.add_dependency(
        Factory.create_dependency("F", {"version": "^1.0", "python": "<5.0"})
    )
    package_c.add_dependency(
        Factory.create_dependency("F", {"version": "^1.0", "python": "<4.0"})
    )
    package_d.add_dependency(Factory.create_dependency("F", "*"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)
    repo.add_package(package_e)
    repo.add_package(package_f)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_e},
            {"job": "install", "package": package_f},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_c},
        ],
    )


def test_solver_sub_dependencies_with_not_supported_python_version(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "^3.5")
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_b.python_versions = "<2.0"

    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "<2.0"})
    )

    repo.add_package(package_a)
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(transaction, [{"job": "install", "package": package_a}])


def test_solver_sub_dependencies_with_not_supported_python_version_transitive(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "^3.4")

    package.add_dependency(
        Factory.create_dependency("httpx", {"version": "^0.17.1", "python": "^3.6"})
    )

    httpx = get_package("httpx", "0.17.1")
    httpx.python_versions = ">=3.6"

    httpcore = get_package("httpcore", "0.12.3")
    httpcore.python_versions = ">=3.6"

    sniffio_1_1_0 = get_package("sniffio", "1.1.0")
    sniffio_1_1_0.python_versions = ">=3.5"

    sniffio = get_package("sniffio", "1.2.0")
    sniffio.python_versions = ">=3.5"

    httpx.add_dependency(
        Factory.create_dependency("httpcore", {"version": ">=0.12.1,<0.13"})
    )
    httpx.add_dependency(Factory.create_dependency("sniffio", {"version": "*"}))
    httpcore.add_dependency(Factory.create_dependency("sniffio", {"version": "==1.*"}))

    repo.add_package(httpx)
    repo.add_package(httpcore)
    repo.add_package(sniffio)
    repo.add_package(sniffio_1_1_0)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": sniffio, "skipped": False},
            {"job": "install", "package": httpcore, "skipped": False},
            {"job": "install", "package": httpx, "skipped": False},
        ],
    )


def test_solver_with_dependency_in_both_main_and_dev_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "^3.5")
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "*", "extras": ["foo"]}, groups=["dev"]
        )
    )

    package_a = get_package("A", "1.0")
    package_a.extras = {canonicalize_name("foo"): [get_dependency("C")]}
    package_a.add_dependency(
        Factory.create_dependency("C", {"version": "^1.0", "optional": True})
    )
    package_a.add_dependency(Factory.create_dependency("B", {"version": "^1.0"}))

    package_b = get_package("B", "1.0")

    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("D", "^1.0"))

    package_d = get_package("D", "1.0")

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)

    transaction = solver.solve()

    _ = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_with_dependency_in_both_main_and_dev_dependencies_with_one_more_dependent(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("E", "*"))
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "*", "extras": ["foo"]}, groups=["dev"]
        )
    )

    package_a = get_package("A", "1.0")
    package_a.extras = {canonicalize_name("foo"): [get_dependency("C")]}
    package_a.add_dependency(
        Factory.create_dependency("C", {"version": "^1.0", "optional": True})
    )
    package_a.add_dependency(Factory.create_dependency("B", {"version": "^1.0"}))

    package_b = get_package("B", "1.0")

    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("D", "^1.0"))

    package_d = get_package("D", "1.0")

    package_e = get_package("E", "1.0")
    package_e.add_dependency(Factory.create_dependency("A", "^1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)
    repo.add_package(package_e)

    transaction = solver.solve()

    _ = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_e},
        ],
    )


def test_solver_with_dependency_and_prerelease_sub_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", ">=1.0.0.dev2"))

    repo.add_package(package_a)
    repo.add_package(get_package("B", "0.9.0"))
    repo.add_package(get_package("B", "1.0.0.dev1"))
    repo.add_package(get_package("B", "1.0.0.dev2"))
    repo.add_package(get_package("B", "1.0.0.dev3"))
    package_b = get_package("B", "1.0.0.dev4")
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_with_dependency_and_prerelease_sub_dependencies_increasing_constraints(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
) -> None:
    """Regression test to ensure the solver eventually uses pre-release
    dependencies if the package is progressively constrained enough.

    This is different from test_solver_with_dependency_and_prerelease_sub_dependencies
    above because it also has a wildcard dependency on B at the root level.
    This causes the solver to first narrow B's candidate versions down to
    {0.9.0} at an early level, then eventually down to the empty set once A's
    dependencies are processed at a later level.

    Once the candidate version set is narrowed down to the empty set, the
    solver should re-evaluate available candidate versions from the source, but
    include pre-release versions this time as there are no other options.
    """
    # Note: The order matters here; B must be added before A or the solver
    # evaluates A first and we don't encounter the issue. This is a bit
    # fragile, but the mock call assertions ensure this ordering is maintained.
    package.add_dependency(Factory.create_dependency("B", "*"))
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", ">0.9.0"))

    repo.add_package(package_a)
    repo.add_package(get_package("B", "0.9.0"))
    package_b = get_package("B", "1.0.0.dev4")
    repo.add_package(package_b)

    search_for_spy = mocker.spy(solver._provider, "search_for")
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )

    # The assertions below aren't really the point of this test, but are just
    # being used to ensure the dependency resolution ordering remains the same.
    search_calls = [
        call.args[0]
        for call in search_for_spy.mock_calls
        if call.args[0].name in ("a", "b")
    ]
    assert search_calls == [
        Dependency("a", "*"),
        Dependency("b", "*"),
        Dependency("b", ">0.9.0"),
    ]


def test_solver_circular_dependency(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", "^1.0"))

    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("A", "^1.0"))
    package_b.add_dependency(Factory.create_dependency("C", "^1.0"))

    package_c = get_package("C", "1.0")

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    transaction = solver.solve()

    _ = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_circular_dependency_chain(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", "^1.0"))

    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("C", "^1.0"))

    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("D", "^1.0"))

    package_d = get_package("D", "1.0")
    package_d.add_dependency(Factory.create_dependency("B", "^1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)

    transaction = solver.solve()

    _ = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_dense_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    # The root package depends on packages A0...An-1,
    # And package Ai depends  on packages A0...Ai-1
    # This graph is a transitive tournament
    packages = []
    n = 22
    for i in range(n):
        package_ai = get_package("a" + str(i), "1.0")
        repo.add_package(package_ai)
        packages.append(package_ai)
        package.add_dependency(Factory.create_dependency("a" + str(i), "^1.0"))
        for j in range(i):
            package_ai.add_dependency(Factory.create_dependency("a" + str(j), "^1.0"))

    transaction = solver.solve()

    check_solver_result(
        transaction, [{"job": "install", "package": packages[i]} for i in range(n)]
    )


def test_solver_duplicate_dependencies_same_constraint(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "2.7"})
    )
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": ">=3.4"})
    )

    package_b = get_package("B", "1.0")

    repo.add_package(package_a)
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_duplicate_dependencies_different_constraints(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "<3.4"})
    )
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^2.0", "python": ">=3.4"})
    )

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_duplicate_dependencies_different_constraints_same_requirements(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", {"version": "^1.0"}))
    package_a.add_dependency(Factory.create_dependency("B", {"version": "^2.0"}))

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    with pytest.raises(SolverProblemError) as e:
        solver.solve()

    expected = """\
Version solving failed:
  - root requires A.
  - Incompatible constraints in requirements of a (1.0):
    B (>=1.0,<2.0)
    B (>=2.0,<3.0).
  - No other versions of A are available."""

    assert str(e.value) == expected


@pytest.mark.parametrize("invalid_version, other_version", [("2", "1"), ("1", "2")])
def test_solver_explains_why_neither_release_works(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    invalid_version: str,
    other_version: str,
) -> None:
    package.add_dependency(get_dependency("a"))
    package.add_dependency(get_dependency("b", "1"))
    invalid = get_package("a", invalid_version)
    invalid.add_dependency(get_dependency("x", "1"))
    invalid.add_dependency(get_dependency("x", "2"))
    other = get_package("a", other_version)
    other.add_dependency(get_dependency("b", "2"))
    for candidate in (invalid, other, get_package("b", "1")):
        repo.add_package(candidate)

    with pytest.raises(SolverProblemError) as exc:
        solver.solve()
    message = str(exc.value)
    assert f"a ({invalid_version})" in message
    assert "x (==1)" in message and "x (==2)" in message
    assert f"a ({other_version}) requires b (2)" in message
    assert "root requires b (1)" in message


def test_solver_backtracks_from_inconsistent_extra_requirements(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(get_dependency("a", {"extras": ["foo"]}))
    newer = get_package("a", "2.0")
    newer.add_dependency(get_dependency("b", ">=2"))
    extra = get_dependency("b", "<2", optional=True)
    extra.marker = parse_marker('extra == "foo"')
    newer.add_dependency(extra)
    newer.extras = {canonicalize_name("foo"): [extra]}
    older = get_package("a", "1.0")
    older.extras = {canonicalize_name("foo"): []}
    repo.add_package(newer)
    repo.add_package(older)
    repo.add_package(get_package("b", "2.0"))

    assert solver.solve().get_solved_packages().keys() == {older}


def test_solver_duplicate_dependencies_different_constraints_merge_by_marker(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "<3.4"})
    )
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^2.0", "python": ">=3.4"})
    )
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "!=1.1", "python": "<3.4"})
    )

    package_b10 = get_package("B", "1.0")
    package_b11 = get_package("B", "1.1")
    package_b20 = get_package("B", "2.0")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b11)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_a},
        ],
    )


@pytest.mark.parametrize("git_first", [False, True])
def test_solver_duplicate_dependencies_different_sources_direct_origin_preserved(
    solver: Solver, repo: Repository, package: ProjectPackage, git_first: bool
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    repo.add_package(pendulum)
    repo.add_package(get_package("cleo", "1.0.0"))
    repo.add_package(get_package("demo", "0.1.0"))

    dependency_pypi = Factory.create_dependency("demo", ">=0.1.0")
    dependency_git = Factory.create_dependency(
        "demo", {"git": "https://github.com/demo/demo.git"}, groups=["dev"]
    )
    if git_first:
        package.add_dependency(dependency_git)
        package.add_dependency(dependency_pypi)
    else:
        package.add_dependency(dependency_pypi)
        package.add_dependency(dependency_git)

    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [{"job": "install", "package": pendulum}, {"job": "install", "package": demo}],
    )

    op = ops[1]

    assert op.package.source_type == demo.source_type
    assert op.package.source_reference == DEFAULT_SOURCE_REF
    assert op.package.source_resolved_reference is not None
    assert demo.source_resolved_reference is not None
    assert op.package.source_resolved_reference.startswith(
        demo.source_resolved_reference
    )

    complete_package = solver.provider.complete_package(
        DependencyPackage(package.to_dependency(), package)
    )

    assert len(complete_package.package.all_requires) == 1
    dep = complete_package.package.all_requires[0]

    assert isinstance(dep, VCSDependency)
    assert dep.constraint == demo.version
    assert (dep.name, dep.source_type, dep.source_url, dep.source_reference) == (
        dependency_git.name,
        dependency_git.source_type,
        dependency_git.source_url,
        DEFAULT_SOURCE_REF,
    )


def test_solver_duplicate_dependencies_different_constraints_merge_no_markers(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "1.0"))

    package_a10 = get_package("A", "1.0")
    package_a10.add_dependency(Factory.create_dependency("C", {"version": "^1.0"}))

    package_a20 = get_package("A", "2.0")
    package_a20.add_dependency(
        Factory.create_dependency("C", {"version": "^2.0"})  # incompatible with B
    )
    package_a20.add_dependency(
        Factory.create_dependency("C", {"version": "!=2.1", "python": "3.10"})
    )

    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("C", {"version": "<2.0"}))

    package_c10 = get_package("C", "1.0")
    package_c20 = get_package("C", "2.0")
    package_c21 = get_package("C", "2.1")

    repo.add_package(package_a10)
    repo.add_package(package_a20)
    repo.add_package(package_b)
    repo.add_package(package_c10)
    repo.add_package(package_c20)
    repo.add_package(package_c21)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c10},
            {"job": "install", "package": package_a10},  # only a10, not a20
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_duplicate_dependencies_different_constraints_conflict(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", ">=1.1"))
    package.add_dependency(
        Factory.create_dependency("A", {"version": "<1.1", "python": "3.10"})
    )

    repo.add_package(get_package("A", "1.0"))
    repo.add_package(get_package("A", "1.1"))
    repo.add_package(get_package("A", "1.2"))

    expectation = (
        "Incompatible constraints in requirements of root (1.0):\n"
        "A (>=1.1)\n"
        'A (<1.1) ; python_version == "3.10"'
    )
    with pytest.raises(IncompatibleConstraintsError, match=re.escape(expectation)):
        solver.solve()


def test_solver_duplicate_dependencies_different_constraints_discard_no_markers1(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Initial dependencies:
        A (>=1.0)
        A (<1.2) ; python >= 3.10
        A (<1.1) ; python < 3.10

    Merged dependencies:
        A (>=1.0) ; <empty>
        A (>=1.0,<1.2) ; python >= 3.10
        A (>=1.0,<1.1) ; python < 3.10

    The dependency with an empty marker has to be ignored.
    """
    package.add_dependency(Factory.create_dependency("A", ">=1.0"))
    package.add_dependency(
        Factory.create_dependency("A", {"version": "<1.2", "python": ">=3.10"})
    )
    package.add_dependency(
        Factory.create_dependency("A", {"version": "<1.1", "python": "<3.10"})
    )
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a10 = get_package("A", "1.0")
    package_a11 = get_package("A", "1.1")
    package_a12 = get_package("A", "1.2")
    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("A", "*"))

    repo.add_package(package_a10)
    repo.add_package(package_a11)
    repo.add_package(package_a12)
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            # only a10 and a11, not a12
            {"job": "install", "package": package_a10},
            {"job": "install", "package": package_a11},
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_duplicate_dependencies_different_constraints_discard_no_markers2(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Initial dependencies:
        A (>=1.0)
        A (<1.2) ; python == 3.10

    Merged dependencies:
        A (>=1.0) ; python != 3.10
        A (>=1.0,<1.2) ; python == 3.10

    The first dependency has to be ignored
    because it is not compatible with the project's python constraint.
    """
    set_package_python_versions(solver.provider, "~3.10")
    package.add_dependency(Factory.create_dependency("A", ">=1.0"))
    package.add_dependency(
        Factory.create_dependency("A", {"version": "<1.2", "python": "3.10"})
    )
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a10 = get_package("A", "1.0")
    package_a11 = get_package("A", "1.1")
    package_a12 = get_package("A", "1.2")
    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("A", "*"))

    repo.add_package(package_a10)
    repo.add_package(package_a11)
    repo.add_package(package_a12)
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a11},  # only a11, not a12
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_duplicate_dependencies_different_constraints_discard_no_markers3(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Initial dependencies:
        A (>=1.0)
        A (<1.2) ; python == 3.10

    Merged dependencies:
        A (>=1.0) ; python != 3.10
        A (>=1.0,<1.2) ; python == 3.10

    The first dependency has to be ignored
    because it is not compatible with the current environment.
    """
    package.add_dependency(Factory.create_dependency("A", ">=1.0"))
    package.add_dependency(
        Factory.create_dependency("A", {"version": "<1.2", "python": "3.10"})
    )
    package.add_dependency(Factory.create_dependency("B", "*"))

    package_a10 = get_package("A", "1.0")
    package_a11 = get_package("A", "1.1")
    package_a12 = get_package("A", "1.2")
    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("A", "*"))

    repo.add_package(package_a10)
    repo.add_package(package_a11)
    repo.add_package(package_a12)
    repo.add_package(package_b)

    with solver.use_environment(MockEnv((3, 10, 0))):
        transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a11},  # only a11, not a12
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_duplicate_dependencies_ignore_overrides_with_empty_marker_intersection(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Distinct requirements per marker:
    * Python 2.7: A (which requires B) and B
    * Python 3.6: same as Python 2.7 but with different versions
    * Python 3.7: only A
    * Python 3.8: only B
    """
    package.add_dependency(
        Factory.create_dependency("A", {"version": "1.0", "python": "~2.7"})
    )
    package.add_dependency(
        Factory.create_dependency("A", {"version": "2.0", "python": "~3.6"})
    )
    package.add_dependency(
        Factory.create_dependency("A", {"version": "3.0", "python": "~3.7"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "1.0", "python": "~2.7"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "2.0", "python": "~3.6"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "3.0", "python": "~3.8"})
    )

    package_a10 = get_package("A", "1.0")
    package_a10.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "~2.7"})
    )

    package_a20 = get_package("A", "2.0")
    package_a20.add_dependency(
        Factory.create_dependency("B", {"version": "^2.0", "python": "~3.6"})
    )

    package_a30 = get_package("A", "3.0")  # no dep to B

    package_b10 = get_package("B", "1.0")
    package_b11 = get_package("B", "1.1")
    package_b20 = get_package("B", "2.0")
    package_b21 = get_package("B", "2.1")
    package_b30 = get_package("B", "3.0")

    repo.add_package(package_a10)
    repo.add_package(package_a20)
    repo.add_package(package_a30)
    repo.add_package(package_b10)
    repo.add_package(package_b11)
    repo.add_package(package_b20)
    repo.add_package(package_b21)
    repo.add_package(package_b30)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_a10},
            {"job": "install", "package": package_a20},
            {"job": "install", "package": package_a30},
            {"job": "install", "package": package_b30},
        ],
    )


def test_solver_duplicate_dependencies_ignore_overrides_with_empty_marker_intersection2(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Empty intersection between top level dependency and transitive dependency.
    """
    package.add_dependency(Factory.create_dependency("A", {"version": "1.0"}))
    package.add_dependency(
        Factory.create_dependency("B", {"version": ">=2.0", "python": ">=3.7"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "*", "python": "<3.7"})
    )

    package_a10 = get_package("A", "1.0")
    package_a10.add_dependency(
        Factory.create_dependency("B", {"version": ">=2.0", "python": ">=3.7"})
    )
    package_a10.add_dependency(
        Factory.create_dependency("B", {"version": "*", "python": "<3.7"})
    )

    package_b10 = get_package("B", "1.0")
    package_b10.python_versions = "<3.7"
    package_b20 = get_package("B", "2.0")
    package_b20.python_versions = ">=3.7"

    repo.add_package(package_a10)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_a10},
        ],
    )


def test_solver_duplicate_dependencies_sub_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))

    package_a = get_package("A", "1.0")
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "<3.4"})
    )
    package_a.add_dependency(
        Factory.create_dependency("B", {"version": "^2.0", "python": ">=3.4"})
    )

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")
    package_b10.add_dependency(Factory.create_dependency("C", "1.2"))
    package_b20.add_dependency(Factory.create_dependency("C", "1.5"))

    package_c12 = get_package("C", "1.2")
    package_c15 = get_package("C", "1.5")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b20)
    repo.add_package(package_c12)
    repo.add_package(package_c15)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c12},
            {"job": "install", "package": package_c15},
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_duplicate_dependencies_conditional_sibling_with_transitive_conflict(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Regression test for https://github.com/python-poetry/poetry/issues/5506.

    The root depends on A and on B with two mutually exclusive markers
    selecting different versions of B. A itself transitively forces a
    specific version of B. On the override branch where A's marker does
    not apply, A must be ignored - otherwise A's transitive constraint
    on B spuriously conflicts with the overridden version of B.
    """
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "1.0", "markers": "sys_platform != 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "B", {"version": "1.0", "markers": "sys_platform != 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "B", {"version": "2.0", "markers": "sys_platform == 'darwin'"}
        )
    )

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", "1.0"))

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b20},
        ],
    )


def test_solver_conditional_sibling_with_transitive_conflict_single_constraint(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Regression test for https://github.com/python-poetry/poetry/issues/5506.

    Unlike the multi-constraint variant above, B is required by the root with
    only a single constraint guarded by a marker. The conflicting requirement
    for B is contributed transitively by A, whose marker is disjoint with B's.
    Since B is not a duplicate in the root's own requirements, no override is
    triggered for it directly: the root must instead be split on A's marker so
    that A (and its transitive dependency on B 1.0) is dropped in the marker
    world where the root pins B 2.0.
    """
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "1.0", "markers": "sys_platform != 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "B", {"version": "2.0", "markers": "sys_platform == 'darwin'"}
        )
    )

    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", "1.0"))

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b20},
        ],
    )

    solved_packages = transaction.get_solved_packages()
    assert solved_packages[package_a].markers[MAIN_GROUP] == parse_marker(
        "sys_platform != 'darwin'"
    )
    assert solved_packages[package_b10].markers[MAIN_GROUP] == parse_marker(
        "sys_platform != 'darwin'"
    )
    assert solved_packages[package_b20].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'darwin'"
    )


def test_solver_conditional_transitive_conflict_without_root_requirement(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Regression test for https://github.com/python-poetry/poetry/issues/5506.

    Neither clashing requirement on B comes from the root. The root depends on C
    and D under mutually exclusive markers, and C and D each require a different,
    incompatible version of B. The two requirements on B come from different
    packages, so the provider never pairs them up; but as they never apply
    together, resolution should still succeed by handling each marker case
    separately rather than reporting a conflict.
    """
    package.add_dependency(
        Factory.create_dependency(
            "C", {"version": "1.0", "markers": "sys_platform != 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "D", {"version": "1.0", "markers": "sys_platform == 'darwin'"}
        )
    )

    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("B", "1.0"))
    package_d = get_package("D", "1.0")
    package_d.add_dependency(Factory.create_dependency("B", "2.0"))

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")

    repo.add_package(package_c)
    repo.add_package(package_d)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_d},
        ],
    )

    solved_packages = transaction.get_solved_packages()
    assert solved_packages[package_c].markers[MAIN_GROUP] == parse_marker(
        "sys_platform != 'darwin'"
    )
    assert solved_packages[package_d].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'darwin'"
    )
    assert solved_packages[package_b10].markers[MAIN_GROUP] == parse_marker(
        "sys_platform != 'darwin'"
    )
    assert solved_packages[package_b20].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'darwin'"
    )


def test_solver_keeps_same_requirement_under_different_markers_when_split(
    solver: Solver, repo: Repository, package: ProjectPackage, io: NullIO
) -> None:
    """
    The requirements of the root package on "gate" split the solve by platform,
    but "a" must still require "t" on both platforms.
    """
    for version, platform in (("1.0", "linux"), ("2.0", "win32")):
        package.add_dependency(
            get_dependency("gate", {"version": version, "platform": platform})
        )
        repo.add_package(get_package("gate", version))
    package.add_dependency(get_dependency("a", "*"))
    package_a = get_package("a", "1.0")
    for platform in ("linux", "win32"):
        package_a.add_dependency(
            get_dependency("t", {"version": "1.0", "platform": platform})
        )
    package_t = get_package("t", "1.0")
    repo.add_package(package_a)
    repo.add_package(package_t)

    locked = list(solver.solve().get_solved_packages())

    locked_a = next(p for p in locked if p.name == "a")
    assert {dep.to_pep_508() for dep in locked_a.requires} == {
        't (==1.0) ; sys_platform == "linux" or sys_platform == "win32"',
    }
    # The dependency must be found on both platforms
    # when installing with re-resolving from the lock.
    locked_pool = RepositoryPool([Repository("locked", locked)])
    for platform in ("linux", "win32"):
        installer = Solver(package, locked_pool, [], locked, io)
        with installer.use_environment(MockEnv(platform=platform)):
            assert package_t in installer.solve().get_solved_packages()


def test_solver_conditional_transitive_conflict_nested_independent_splits(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Regression test for https://github.com/python-poetry/poetry/issues/5506.

    Two independent version conflicts: one on B (distinguished only by
    ``sys_platform``) and one on F (distinguished only by ``python_version``).
    Resolving the first requires splitting on ``sys_platform``; the second
    conflict then surfaces within each side and requires a further split on
    ``python_version``. Each package must end up with exactly its own marker, with
    no marker from the other conflict mixed in.
    """
    package.add_dependency(
        Factory.create_dependency(
            "C", {"version": "1.0", "markers": "sys_platform != 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "D", {"version": "1.0", "markers": "sys_platform == 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "E", {"version": "1.0", "markers": "python_version < '3.9'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "G", {"version": "1.0", "markers": "python_version >= '3.9'"}
        )
    )

    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("B", "1.0"))
    package_d = get_package("D", "1.0")
    package_d.add_dependency(Factory.create_dependency("B", "2.0"))
    package_e = get_package("E", "1.0")
    package_e.add_dependency(Factory.create_dependency("F", "1.0"))
    package_g = get_package("G", "1.0")
    package_g.add_dependency(Factory.create_dependency("F", "2.0"))

    package_b10 = get_package("B", "1.0")
    package_b20 = get_package("B", "2.0")
    package_f10 = get_package("F", "1.0")
    package_f20 = get_package("F", "2.0")

    for pkg in (
        package_c,
        package_d,
        package_e,
        package_g,
        package_b10,
        package_b20,
        package_f10,
        package_f20,
    ):
        repo.add_package(pkg)

    transaction = solver.solve()

    solved_packages = transaction.get_solved_packages()
    assert solved_packages[package_b10].markers[MAIN_GROUP] == parse_marker(
        "sys_platform != 'darwin'"
    )
    assert solved_packages[package_b20].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'darwin'"
    )
    assert solved_packages[package_f10].markers[MAIN_GROUP] == parse_marker(
        "python_version < '3.9'"
    )
    assert solved_packages[package_f20].markers[MAIN_GROUP] == parse_marker(
        "python_version >= '3.9'"
    )

    # A new solve must start outside both nested branches.
    assert solver.solve().get_solved_packages() == solved_packages


def test_solver_splits_when_versions_fail_for_different_reasons(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """Every pair of requirements overlaps, but no environment needs all three."""
    package.add_dependency(get_dependency("a"))
    a1, a2, a3 = (get_package("a", version) for version in ("1.0", "2.0", "3.0"))
    a1.add_dependency(
        get_dependency("missing1", {"markers": "sys_platform != 'linux'"})
    )
    a2.add_dependency(
        get_dependency("missing2", {"markers": "sys_platform != 'win32'"})
    )
    a3.add_dependency(
        get_dependency(
            "missing3",
            {"markers": "sys_platform == 'linux' or sys_platform == 'win32'"},
        )
    )
    for candidate in (a1, a2, a3):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved[a1].markers[MAIN_GROUP] == parse_marker("sys_platform == 'linux'")
    assert solved[a2].markers[MAIN_GROUP] == parse_marker("sys_platform == 'win32'")
    assert solved[a3].markers[MAIN_GROUP] == parse_marker(
        "sys_platform != 'linux' and sys_platform != 'win32'"
    )


def test_solver_conditional_transitive_conflict_overlapping_markers_still_fails(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    The #5506 recovery must only apply when the clashing requirements are never
    active together. Here C and D apply under markers that can both be true at
    once, so their incompatible requirements on B are a genuine conflict and
    resolution must still fail.
    """
    package.add_dependency(
        Factory.create_dependency(
            "C", {"version": "1.0", "markers": "sys_platform != 'darwin'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "D", {"version": "1.0", "markers": "python_version >= '3.9'"}
        )
    )

    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("B", "1.0"))
    package_d = get_package("D", "1.0")
    package_d.add_dependency(Factory.create_dependency("B", "2.0"))

    repo.add_package(package_c)
    repo.add_package(package_d)
    repo.add_package(get_package("B", "1.0"))
    repo.add_package(get_package("B", "2.0"))

    with pytest.raises(SolverProblemError):
        solver.solve()


@pytest.fixture
def conflicting_dependency_extras(
    package: ProjectPackage, repo: Repository
) -> tuple[Package, Package]:
    shared = get_package("shared", "1.0")
    repo.add_package(shared)
    target1 = get_package("target", "1.0")
    target2 = get_package("target", "2.0")
    local_requirements = {}
    root_requirements = {}
    # Reuse extra names to check that disabling y at the root doesn't disable shared[y].
    for root_extra, local_extra, candidate in (
        ("x", "y", target1),
        ("y", "x", target2),
    ):
        repo.add_package(candidate)
        requirement = get_dependency(
            "target",
            {"version": str(candidate.version), "markers": f"extra == '{local_extra}'"},
            optional=True,
        )
        shared.add_dependency(requirement)
        local_requirements[canonicalize_name(local_extra)] = [requirement]

        parent = get_package(f"parent-{root_extra}", "1.0")
        parent.add_dependency(get_dependency("shared", {"extras": [local_extra]}))
        repo.add_package(parent)

        root_requirement = get_dependency(parent.name, "*", optional=True)
        extra = canonicalize_name(root_extra)
        root_requirement._in_extras = [extra]
        root_requirements[extra] = [root_requirement]
        package.add_dependency(root_requirement)
    shared.extras = local_requirements
    package.extras = root_requirements
    return target1, target2


def test_solver_splits_conflict_under_exclusive_root_extras(
    solver: Solver,
    package: ProjectPackage,
    pool: RepositoryPool,
    io: NullIO,
    conflicting_dependency_extras: tuple[Package, Package],
) -> None:
    package.extras[canonicalize_name("x")][0].marker = parse_marker("extra != 'y'")
    package.extras[canonicalize_name("y")][0].marker = parse_marker("extra != 'x'")
    package.add_dependency(get_dependency("target", "*"))

    target1, target2 = conflicting_dependency_extras
    solved = solver.solve().get_solved_packages()
    markers = {
        target: solved[target].markers[MAIN_GROUP] for target in (target1, target2)
    }
    for extras, expected in (({"x"}, target1), ({"y"}, target2)):
        assert [
            target
            for target, marker in markers.items()
            if marker.validate({"extra": extras})
        ] == [expected]
    for extras in (set(), {"x", "y"}):
        assert (
            sum(marker.validate({"extra": extras}) for marker in markers.values()) == 1
        )

    solver = Solver(
        package, pool, [], [], io, active_root_extras=[canonicalize_name("x")]
    )
    with solver.use_environment(MockEnv()):
        selected = solver.solve().get_solved_packages()
    assert target1 in selected
    assert target2 not in selected


@pytest.mark.usefixtures("conflicting_dependency_extras")
def test_solver_rejects_conflict_under_overlapping_root_extras(solver: Solver) -> None:
    with pytest.raises(SolverProblemError) as error:
        solver.solve()
    message = str(error.value)
    assert 'shared[y] (1.0) requires target (1.0) when extra == "x"' in message
    assert 'shared[x] (1.0) requires target (2.0) when extra == "y"' in message


def test_solver_ignores_featured_package_duplicate_outside_parent_marker(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        get_dependency(
            "shared",
            {"version": "1.0", "extras": ["feature"], "platform": "linux"},
        )
    )
    shared = get_package("shared", "1.0")
    feature = get_dependency("leaf", {"markers": "extra == 'feature'"}, optional=True)
    shared.extras = {canonicalize_name("feature"): [feature]}
    shared.add_dependency(feature)
    shared.add_dependency(
        get_dependency("shared", {"version": "2.0", "platform": "win32"})
    )
    leaf = get_package("leaf", "1.0")
    repo.add_package(shared)
    repo.add_package(leaf)

    solved = solver.solve().get_solved_packages()
    assert solved.keys() == {shared, leaf}
    for info in solved.values():
        assert info.markers[MAIN_GROUP] == parse_marker("sys_platform == 'linux'")


def test_solver_ignores_duplicate_overlap_outside_parent_marker(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        get_dependency(
            "parent", {"markers": "sys_platform == 'linux' or sys_platform == 'darwin'"}
        )
    )
    package.add_dependency(get_dependency("unrelated", "*"))
    parent = get_package("parent", "1.0")
    parent.add_dependency(
        get_dependency(
            "target",
            {"version": "1.0", "markers": "sys_platform != 'darwin'"},
        )
    )
    parent.add_dependency(
        get_dependency(
            "target",
            {"version": "2.0", "markers": "sys_platform != 'linux'"},
        )
    )
    unrelated = get_package("unrelated", "1.0")
    target1 = get_package("target", "1.0")
    target2 = get_package("target", "2.0")
    for candidate in (parent, unrelated, target1, target2):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert solved[target1].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'linux'"
    )
    assert solved[target2].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'darwin'"
    )
    assert solved[unrelated].markers[MAIN_GROUP].is_any()


def _platforms(marker: Any) -> set[str]:
    return {
        platform
        for platform in ("linux", "darwin", "win32")
        if marker.validate({"sys_platform": platform})
    }


def test_solver_splits_transitive_conflict_with_disjoint_root_markers(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(get_dependency("t", {"version": "1.0", "platform": "linux"}))
    package.add_dependency(get_dependency("p1", {"version": "*", "platform": "win32"}))
    p1 = get_package("p1", "1.0")
    p1.add_dependency(get_dependency("t", "*"))
    p1.add_dependency(get_dependency("q", "*"))
    q = get_package("q", "1.0")
    q.add_dependency(get_dependency("t", "2.0"))
    t1 = get_package("t", "1.0")
    t2 = get_package("t", "2.0")
    for candidate in (p1, q, t1, t2):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert _platforms(solved[t1].markers[MAIN_GROUP]) == {"linux"}
    assert _platforms(solved[t2].markers[MAIN_GROUP]) == {"win32"}


@pytest.mark.parametrize(
    ("requirements", "expected"),
    [
        (
            [(">=1.0", None), ("<2.0", "win32")],
            {"1.0": {"win32"}, "3.0": {"linux"}},
        ),
        (
            [("1.0", "linux"), ("3.0", "win32")],
            {"1.0": {"linux"}, "3.0": {"win32"}},
        ),
        (
            [("3.0", "win32")],
            {"3.0": {"win32"}},
        ),
    ],
)
def test_solver_keeps_duplicate_variant_when_parent_scope_widens_later(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    requirements: list[tuple[str, str | None]],
    expected: dict[str, set[str]],
) -> None:
    package.add_dependency(get_dependency("a", {"version": "<2", "platform": "linux"}))
    package.add_dependency(get_dependency("z", "*"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m", "*"))
    m = get_package("m", "1.0")
    m.add_dependency(get_dependency("a", {"version": "*", "platform": "win32"}))
    a = get_package("a", "1.0")
    for constraint, platform in requirements:
        spec: dict[str, Any] = {"version": constraint}
        if platform is not None:
            spec["platform"] = platform
        a.add_dependency(get_dependency("t", spec))
    targets = {version: get_package("t", version) for version in ("1.0", "3.0")}
    for candidate in (z, m, a, *targets.values()):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert _platforms(solved[a].markers[MAIN_GROUP]) == {"linux", "win32"}
    assert {
        version: _platforms(solved[target].markers[MAIN_GROUP])
        for version, target in targets.items()
        if target in solved
    } == expected


def test_solver_keeps_dependency_in_all_splits_when_parent_scope_widens_later(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    The requirements of "gate" split the solve by Python version. "a" is selected
    for linux first and only required on win32 later. Its dependency "t" is
    irrelevant for linux in one of the splits, but it must not be lost for win32.
    """
    package.add_dependency(get_dependency("a", {"version": "<2", "platform": "linux"}))
    package.add_dependency(get_dependency("z", "*"))
    package.add_dependency(
        get_dependency("gate", {"version": "1.0", "python": ">=3.10"})
    )
    package.add_dependency(
        get_dependency("gate", {"version": "2.0", "python": "<3.10"})
    )
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m", "*"))
    m = get_package("m", "1.0")
    m.add_dependency(get_dependency("a", {"version": "*", "platform": "win32"}))
    a = get_package("a", "1.0")
    a.add_dependency(
        get_dependency(
            "t", {"markers": "sys_platform == 'win32' or python_version < '3.10'"}
        )
    )
    t = get_package("t", "1.0")
    for candidate in (
        z,
        m,
        a,
        t,
        get_package("gate", "1.0"),
        get_package("gate", "2.0"),
    ):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    def environments(target: Package) -> set[tuple[str, str]]:
        marker = solved[target].markers[MAIN_GROUP]
        return {
            (platform, python)
            for platform in ("linux", "win32")
            for python in ("3.9", "3.10")
            if marker.validate(
                {
                    "sys_platform": platform,
                    "python_version": python,
                    "python_full_version": f"{python}.0",
                }
            )
        }

    assert environments(a) == {
        ("linux", "3.9"),
        ("linux", "3.10"),
        ("win32", "3.9"),
        ("win32", "3.10"),
    }
    assert environments(t) == {("linux", "3.9"), ("win32", "3.9"), ("win32", "3.10")}


def test_solver_retries_when_a_cycle_reaches_a_skipped_dependency(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(get_dependency("a", {"version": "<2", "platform": "linux"}))
    package.add_dependency(get_dependency("d", {"platform": "win32"}))
    a, b, c, d = [get_package(name, "1.0") for name in "abcd"]
    for left, right in ((a, b), (b, c), (c, d)):
        left.add_dependency(get_dependency(right.name))
        right.add_dependency(get_dependency(left.name))
    a.add_dependency(get_dependency("leaf", {"platform": "win32"}))
    leaf = get_package("leaf", "1.0")
    for candidate in (a, b, c, d, leaf):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert _platforms(solved[leaf].markers[MAIN_GROUP]) == {"win32"}


def test_solver_keeps_marker_when_a_later_requirement_closes_a_cycle(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    b 2.0 is selected on Windows. Reaching it through a also exposes its
    Linux requirement on a 2.0. The conflict between a 1.0 and b 2.0 must
    retain that marker even though PubGrub combines the two terms about a.
    """
    package.add_dependency(get_dependency("a", "1.0"))
    package.add_dependency(get_dependency("b", {"version": "2.0", "platform": "win32"}))
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("b"))
    b1 = get_package("b", "1.0")
    b2 = get_package("b", "2.0")
    b2.add_dependency(get_dependency("a", {"version": "2.0", "platform": "linux"}))
    for candidate in (a, b1, b2):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved[b1].markers[MAIN_GROUP] == parse_marker("sys_platform == 'linux'")
    assert solved[b2].markers[MAIN_GROUP] == parse_marker("sys_platform != 'linux'")


def test_solver_does_not_widen_a_version_past_its_python_constraint(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(get_dependency("a", {"version": "2.0", "python": "<3.12"}))
    package.add_dependency(get_dependency("z"))
    a1 = get_package("a", "1.0")
    a2 = get_package("a", "2.0")
    a2.python_versions = "<3.12"
    # Packages with dependencies are selected first, so "m" requires "a" too late.
    a2.add_dependency(get_dependency("leaf"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m"))
    m = get_package("m", "1.0")
    m.add_dependency(get_dependency("a", {"python": ">=3.12"}))
    for candidate in (a1, a2, z, m, get_package("leaf", "1.0")):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert solved[a1].markers[MAIN_GROUP] == parse_marker("python_version >= '3.12'")
    assert solved[a2].markers[MAIN_GROUP] == parse_marker("python_version < '3.12'")


def test_solver_omits_a_package_reached_only_with_an_empty_marker(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(get_dependency("b"))
    b1 = get_package("b", "1.0")
    b1.add_dependency(
        get_dependency("d", {"version": "<2", "markers": "sys_platform != 'linux'"})
    )
    b2 = get_package("b", "2.0")
    b2.add_dependency(get_dependency("d", {"version": "1.0", "platform": "linux"}))
    d1 = get_package("d", "1.0")
    d1.add_dependency(
        get_dependency("b", {"version": "<2", "markers": "sys_platform != 'win32'"})
    )
    d1.add_dependency(get_dependency("f", {"version": ">=2", "platform": "linux"}))
    f2 = get_package("f", "2.0")
    for candidate in (b1, b2, d1, f2):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert solved[d1].markers[MAIN_GROUP] == parse_marker("sys_platform != 'linux'")
    assert f2 not in solved


def test_solver_does_not_retry_for_an_unselected_package_extra(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(get_dependency("parent", {"extras": ["foo"]}))
    parent = get_package("parent", "1.0")
    child = get_dependency(
        "child",
        {
            "markers": "(extra == 'foo' and sys_platform == 'linux')"
            " or (extra == 'bar' and sys_platform == 'win32')",
        },
        optional=True,
    )
    parent.add_dependency(child)
    parent.extras = {canonicalize_name(extra): [child] for extra in ("foo", "bar")}
    child_package = get_package("child", "1.0")
    child_package.add_dependency(get_dependency("leaf", {"platform": "win32"}))
    repo.add_package(parent)
    repo.add_package(child_package)

    solved = solver.solve().get_solved_packages()
    assert _platforms(solved[child_package].markers[MAIN_GROUP]) == {"linux"}
    assert not solver._branches


@pytest.mark.parametrize("minimum", ["1", "2"])
def test_later_path_narrows_a_previously_split_requirement(
    solver: Solver, repo: Repository, package: ProjectPackage, minimum: str
) -> None:
    package.add_dependency(get_dependency("a", {"markers": "sys_platform != 'win32'"}))
    package.add_dependency(get_dependency("z"))
    a = get_package("a", "1")
    a.add_dependency(get_dependency("t", f">={minimum}"))
    a.add_dependency(get_dependency("t", {"version": "2", "platform": "darwin"}))
    a.add_dependency(get_dependency("t", {"version": "1", "platform": "win32"}))
    z = get_package("z", "1")
    z.add_dependency(get_dependency("a", {"platform": "win32"}))
    repo.add_package(a)
    repo.add_package(z)
    for version in ("1", "2", "3"):
        repo.add_package(get_package("t", version))

    if minimum == "2":
        with pytest.raises(SolverProblemError):
            solver.solve()
    else:
        solved = solver.solve().get_solved_packages()
        assert {
            str(p.version): _platforms(info.markers[MAIN_GROUP])
            for p, info in solved.items()
            if p.name == "t"
        } == {"1": {"win32"}, "2": {"darwin"}, "3": {"linux"}}


def test_solver_keeps_duplicate_variant_required_by_another_parent(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        get_dependency(
            "a", {"markers": "sys_platform == 'linux' or sys_platform == 'darwin'"}
        )
    )
    package.add_dependency(get_dependency("z", "*"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("a", {"version": "*", "platform": "win32"}))
    a = get_package("a", "1.0")
    targets = {}
    for version, platform in (("1.0", "linux"), ("2.0", "darwin"), ("3.0", "win32")):
        a.add_dependency(
            get_dependency("t", {"version": version, "platform": platform})
        )
        targets[platform] = get_package("t", version)
    for candidate in (z, a, *targets.values()):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert _platforms(solved[a].markers[MAIN_GROUP]) == {"linux", "darwin", "win32"}
    for platform, target in targets.items():
        assert target in solved, f"t {target.version} missing"
        assert _platforms(solved[target].markers[MAIN_GROUP]) == {platform}


def test_solver_reresolves_dependencies_kept_under_different_markers(
    solver: Solver, repo: Repository, package: ProjectPackage, io: NullIO
) -> None:
    package.add_dependency(get_dependency("a", {"version": "<2", "platform": "linux"}))
    package.add_dependency(get_dependency("z", "*"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m", "*"))
    m = get_package("m", "1.0")
    m.add_dependency(get_dependency("a", {"platform": "win32"}))
    a = get_package("a", "1.0")
    for platform in ("linux", "win32"):
        a.add_dependency(get_dependency("t", {"version": "1.0", "platform": platform}))
    target = get_package("t", "1.0")
    for candidate in (z, m, a, target):
        repo.add_package(candidate)

    locked = list(solver.solve().get_solved_packages())
    locked_pool = RepositoryPool([Repository("locked", locked)])
    for platform in ("linux", "win32"):
        resolver = Solver(package, locked_pool, [], locked, io)
        with resolver.use_environment(MockEnv(platform=platform)):
            assert target in resolver.solve().get_solved_packages()


def test_solver_reports_duplicate_overlap_brought_into_scope_later(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        get_dependency(
            "a",
            {
                "version": "<2",
                "markers": "sys_platform == 'linux' or sys_platform == 'darwin'",
            },
        )
    )
    package.add_dependency(get_dependency("z", "*"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m", "*"))
    m = get_package("m", "1.0")
    m.add_dependency(get_dependency("a", {"version": "*", "platform": "win32"}))
    a = get_package("a", "1.0")
    a.add_dependency(
        get_dependency("t", {"version": "1.0", "markers": "sys_platform != 'darwin'"})
    )
    a.add_dependency(
        get_dependency("t", {"version": "2.0", "markers": "sys_platform != 'linux'"})
    )
    for candidate in (z, m, a, get_package("t", "1.0"), get_package("t", "2.0")):
        repo.add_package(candidate)

    with pytest.raises(SolverProblemError, match="Incompatible constraints"):
        solver.solve()


@pytest.mark.parametrize("first_platform", ["win32", "linux"])
def test_solver_reports_direct_origin_overlap_brought_into_scope_later(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
    first_platform: str,
) -> None:
    """
    On win32, a requires t 1.0 (via URL) and t >=2.0, which is not solvable.
    This must also be noticed if a is first only required on another platform.
    """
    url = "https://example.org/t-1.0-py3-none-any.whl"
    package.add_dependency(
        get_dependency("a", {"version": "<2", "platform": first_platform})
    )
    package.add_dependency(get_dependency("z", "*"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m", "*"))
    m = get_package("m", "1.0")
    m.add_dependency(get_dependency("a", {"version": "*", "platform": "win32"}))
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("t", {"url": url, "platform": "win32"}))
    a.add_dependency(get_dependency("t", ">=2.0"))
    for candidate in (z, m, a, get_package("t", "2.0")):
        repo.add_package(candidate)
    mocker.patch.object(
        solver.provider,
        "_search_for_url",
        return_value=Package("t", "1.0", source_type="url", source_url=url),
    )

    # When the URL is fetched late, candidate selection detects the conflict.
    with pytest.raises(SolverProblemError, match=r"t \(>=2\.0\)"):
        solver.solve()


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("requires", [None, "z", "missing"])
def test_solver_later_path_requires_an_already_selected_version_from_a_url(
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
    pool: RepositoryPool,
    io: NullIO,
    locked: bool,
    requires: str | None,
) -> None:
    package.add_dependency(get_dependency("a", {"version": "1.0", "platform": "linux"}))
    package.add_dependency(get_dependency("z"))
    package.add_dependency(get_dependency("x"))
    url = "https://example.org/x-2.0-py3-none-any.whl"
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("x", {"url": url, "platform": "win32"}))
    z = get_package("z", "2.0")
    z.add_dependency(get_dependency("a", {"platform": "win32"}))
    index = get_package("x", "2.0")
    for candidate in (a, get_package("z", "1.0"), z, index):
        repo.add_package(candidate)
    solver = Solver(package, pool, [], [index] if locked else [], io)
    direct = Package("x", "2.0", source_type="url", source_url=url)
    if requires:
        # Requiring z <2 or a missing package should rule out z 2.0 on
        # Windows, removing the only path that requires the direct origin.
        direct.add_dependency(get_dependency(requires, "<2"))
    mocker.patch.object(solver.provider, "_search_for_url", return_value=direct)

    solved = solver.solve().get_solved_packages()

    if requires:
        assert direct not in solved
        assert solved[index].markers[MAIN_GROUP].is_any()
        assert not solved[z].markers[MAIN_GROUP].validate({"sys_platform": "win32"})
    else:
        assert solved[direct].markers[MAIN_GROUP] == parse_marker(
            "sys_platform == 'win32'"
        )
        assert solved[index].markers[MAIN_GROUP] == parse_marker(
            "sys_platform != 'win32'"
        )


def test_solver_does_not_fetch_an_unreachable_duplicate_origin(
    solver: Solver, repo: Repository, package: ProjectPackage, mocker: MockerFixture
) -> None:
    package.add_dependency(get_dependency("a", {"platform": "linux"}))
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("t", ">=2.0"))
    a.add_dependency(
        get_dependency(
            "t",
            {"url": "https://example.org/t-1.0-py3-none-any.whl", "platform": "win32"},
        )
    )
    t = get_package("t", "2.0")
    repo.add_package(a)
    repo.add_package(t)
    fetch = mocker.patch.object(solver.provider, "_search_for_url")

    solved = solver.solve().get_solved_packages()
    fetch.assert_not_called()
    assert _platforms(solved[t].markers[MAIN_GROUP]) == {"linux"}


def test_solver_does_not_fetch_a_dependency_outside_the_current_solve(
    solver: Solver, repo: Repository, package: ProjectPackage, mocker: MockerFixture
) -> None:
    package.add_dependency(
        get_dependency(
            "a", {"markers": "sys_platform == 'linux' or sys_platform == 'win32'"}
        )
    )
    package.add_dependency(
        get_dependency("gate", {"version": "1.0", "markers": "sys_platform != 'win32'"})
    )
    package.add_dependency(
        get_dependency("gate", {"version": "2.0", "platform": "win32"})
    )
    gate1 = get_package("gate", "1.0")
    gate1.add_dependency(get_dependency("a", {"version": "2.0", "platform": "linux"}))
    gate2 = get_package("gate", "2.0")
    gate2.add_dependency(get_dependency("a", "1.0"))

    a1 = get_package("a", "1.0")
    a2 = get_package("a", "2.0")
    a2.add_dependency(
        get_dependency(
            "missing",
            {
                "url": "https://example.invalid/missing.whl",
                "markers": "sys_platform == 'win32' or sys_platform == 'darwin'",
            },
        )
    )
    for candidate in (gate1, gate2, a1, a2):
        repo.add_package(candidate)
    fetch = mocker.patch.object(solver.provider, "_search_for_url")

    solved = solver.solve().get_solved_packages()
    fetch.assert_not_called()
    assert _platforms(solved[a1].markers[MAIN_GROUP]) == {"win32"}
    assert _platforms(solved[a2].markers[MAIN_GROUP]) == {"linux"}


@pytest.mark.parametrize("other_source", ["url", "index"])
def test_solver_backtracks_from_a_conflicting_source(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
    other_source: str,
) -> None:
    package.add_dependency(get_dependency("parent", {"platform": "win32"}))
    package.add_dependency(
        get_dependency("target", {"version": "1.0", "source": "repo"})
    )
    parent1 = get_package("parent", "1.0")
    parent2 = get_package("parent", "2.0")
    url = "https://example.invalid/target-1.0.whl"
    registry = Package("target", "1.0", source_type="legacy", source_reference="repo")
    if other_source == "url":
        parent2.add_dependency(get_dependency("target", {"url": url}))
        direct = Package("target", "1.0", source_type="url", source_url=url)
        mocker.patch.object(solver.provider, "_search_for_url", return_value=direct)
    else:
        parent2.add_dependency(
            get_dependency("target", {"version": "1.0", "source": "other"})
        )
        other = Package("target", "1.0", source_type="legacy", source_reference="other")
        solver.provider.pool.add_repository(Repository("other", [other]))
    for candidate in (parent1, parent2, registry):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert solved.keys() == {parent1, registry}
    assert not solver._branches


@pytest.mark.parametrize("constraint", [">=2", "*"])
@pytest.mark.parametrize("extras", [True, False])
def test_solver_does_not_inherit_a_disjoint_explicit_source_pin(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    constraint: str,
    extras: bool,
) -> None:
    package.add_dependency(
        get_dependency(
            "target",
            {
                "version": "<2",
                "extras": ["foo"] if extras else [],
                "platform": "linux",
                "source": "private",
            },
        )
    )
    package.add_dependency(get_dependency("parent"))
    parent = get_package("parent", "1.0")
    parent.add_dependency(
        get_dependency(
            "target",
            {
                "version": constraint,
                "extras": ["bar"] if extras else [],
                "platform": "win32",
            },
        )
    )
    private = Package("target", "1.0", source_type="legacy", source_reference="private")
    private.extras = {canonicalize_name("foo"): []}
    solver.provider.pool.add_repository(
        Repository("private", [private]), priority=Priority.EXPLICIT
    )
    public = get_package("target", "2.0")
    public.extras = {canonicalize_name("bar"): []}
    repo.add_package(public)
    repo.add_package(parent)

    solved = solver.solve().get_solved_packages()
    assert _platforms(solved[private].markers[MAIN_GROUP]) == {"linux"}
    assert _platforms(solved[public].markers[MAIN_GROUP]) == {"win32"}


@pytest.mark.parametrize("explicit", ["private", "PyPI"])
def test_explicit_source_scope_survives_locking_and_installation(
    package: ProjectPackage, io: NullIO, explicit: str
) -> None:
    package.add_dependency(
        get_dependency(
            "target", {"source": explicit, "platform": "linux", "extras": ["foo"]}
        )
    )
    package.add_dependency(get_dependency("parent"))
    parent = (
        Package("parent", "1", source_type="legacy", source_reference="private")
        if explicit == "PyPI"
        else get_package("parent", "1")
    )
    parent.add_dependency(
        get_dependency("target", {"platform": "win32", "extras": ["bar"]})
    )
    # The explicit source offers the newer release, so an unqualified
    # search would prefer it if it were allowed.
    pypi = get_package("target", "2" if explicit == "PyPI" else "1")
    private = Package(
        "target",
        "2" if explicit == "private" else "1",
        source_type="legacy",
        source_reference="private",
    )
    pinned, default = (pypi, private) if explicit == "PyPI" else (private, pypi)
    primary = "private" if explicit == "PyPI" else "PyPI"
    pool = RepositoryPool([Repository(primary, [parent, default])])
    pool.add_repository(Repository(explicit, [pinned]), priority=Priority.EXPLICIT)

    locked = list(Solver(package, pool, [], [], io).solve().get_solved_packages())
    solved = Solver(package, pool, [], locked, io).solve().get_solved_packages()
    assert _platforms(solved[pinned].markers[MAIN_GROUP]) == {"linux"}
    assert _platforms(solved[default].markers[MAIN_GROUP]) == {"win32"}

    for platform, expected in (("linux", pinned), ("win32", default)):
        offline = RepositoryPool.from_packages(locked, None, source_pool=pool)
        solver = Solver(package, offline, [], locked, io)
        solver.provider.load_deferred(False)
        with solver.use_environment(MockEnv(platform=platform)):
            ops = solver.solve().calculate_operations()
        assert {op.package for op in ops if not op.skipped} == {parent, expected}


@pytest.mark.parametrize(
    ("active", "inactive"),
    [
        ([], [("1", "", [])]),
        ([], [("1", "", []), ("2", "", [])]),
        ([], [("1", "Linux", []), ("2", "Darwin", [])]),
        ([], [("1", "Linux", ["foo"]), ("2", "Darwin", ["bar"])]),
        (["1"], [("2", "", [])]),
        (["1"], [("2", "", ["bar"])]),
        (["1", "<2"], [("2", "", [])]),
    ],
)
def test_solver_split_count_is_not_exponential_for_unreachable_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    active: list[str],
    inactive: list[tuple[str, str, list[str]]],
) -> None:
    """Each parent has a dependency that does not apply where the parent does."""
    axes = [
        ("sys_platform == 'linux'", "sys_platform != 'linux'"),
        ("python_version >= '3.10'", "python_version < '3.10'"),
        ("platform_machine == 'x86_64'", "platform_machine != 'x86_64'"),
        ("implementation_name == 'cpython'", "implementation_name != 'cpython'"),
        ("os_name == 'posix'", "os_name != 'posix'"),
    ]
    parents = {}
    for i, (marker, inverse_marker) in enumerate(axes):
        package.add_dependency(get_dependency(f"p{i}", {"markers": marker}))
        parent = get_package(f"p{i}", "1.0")
        for version in active:
            parent.add_dependency(
                get_dependency(f"q{i}", {"version": version, "markers": marker})
            )
        for version, system, extras in inactive:
            condition = inverse_marker
            if system:
                condition += f" and platform_system == '{system}'"
            parent.add_dependency(
                get_dependency(
                    f"q{i}",
                    {"version": version, "markers": condition, "extras": extras},
                )
            )
        repo.add_package(parent)
        repo.add_package(get_package(f"q{i}", "1.0"))
        parents[parent] = parse_marker(marker)
        if active:
            parents[get_package(f"q{i}", "1.0")] = parse_marker(marker)

    solved = solver.solve().get_solved_packages()

    assert {p: info.markers[MAIN_GROUP] for p, info in solved.items()} == parents
    assert not solver._branches


@pytest.mark.parametrize("older", ["a", "z"])
def test_solver_can_avoid_a_duplicate_conflict_reached_by_a_later_path(
    solver: Solver, repo: Repository, package: ProjectPackage, older: str
) -> None:
    package.add_dependency(get_dependency("a", {"platform": "linux", "version": "<3"}))
    package.add_dependency(get_dependency("z"))
    a = get_package("a", "2")
    z = get_package("z", "2")
    z.add_dependency(get_dependency("a", {"platform": "win32"}))
    for version in ("1", "2"):
        a.add_dependency(get_dependency("t", {"version": version, "platform": "win32"}))
        repo.add_package(get_package("t", version))
    alternative = get_package(older, "1")
    for candidate in (a, z, alternative):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()
    assert solved.keys() == {alternative, z if older == "a" else a}


@pytest.mark.parametrize("conflict", [False, True])
def test_solver_does_not_split_for_each_later_path(
    solver: Solver, repo: Repository, package: ProjectPackage, conflict: bool
) -> None:
    """
    The dependencies of the parents only apply on the paths through m.
    One version of each target suffices. If t0 is unavailable, only p0
    needs two versions, so only its marker should split the solve.
    """
    axes = [
        ("sys_platform == 'linux'", "sys_platform != 'linux'"),
        ("platform_machine == 'x86_64'", "platform_machine != 'x86_64'"),
        ("implementation_name == 'cpython'", "implementation_name != 'cpython'"),
    ]
    package.add_dependency(get_dependency("z", "*"))
    z = get_package("z", "1.0")
    z.add_dependency(get_dependency("m", "*"))
    m = get_package("m", "1.0")
    expected = {z: "", m: ""}
    for i, (marker, inverse_marker) in enumerate(axes):
        package.add_dependency(
            get_dependency(f"p{i}", {"version": "2.0", "markers": marker})
        )
        m.add_dependency(get_dependency(f"p{i}", {"markers": inverse_marker}))
        parent = get_package(f"p{i}", "2.0")
        parent.add_dependency(
            get_dependency(f"t{i}", {"version": "1.0", "markers": inverse_marker})
        )
        if conflict and i == 0:
            expected[parent] = marker
            expected[get_package("p0", "1.0")] = inverse_marker
        else:
            m.add_dependency(get_dependency(f"t{i}", "*"))
            expected[parent] = ""
            expected[get_package(f"t{i}", "1.0")] = ""
            repo.add_package(get_package(f"t{i}", "2.0"))
    for candidate in expected:
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert {p: info.markers[MAIN_GROUP] for p, info in solved.items()} == {
        p: parse_marker(marker) for p, marker in expected.items()
    }
    assert len(solver._branches) == (2 if conflict else 0)


@pytest.mark.parametrize("keep_x", [False, True])
def test_solver_drops_later_path_when_its_parent_is_downgraded(
    repo: Repository,
    package: ProjectPackage,
    pool: RepositoryPool,
    io: NullIO,
    keep_x: bool,
) -> None:
    """
    z 2.0 reaches a on Windows, where they disagree about x. Choosing z 1.0
    removes that path, so a is only needed on Linux and must not constrain x.
    """
    package.add_dependency(get_dependency("a", {"version": "1.0", "platform": "linux"}))
    package.add_dependency(get_dependency("z"))
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("x", {"version": "1.0", "platform": "win32"}))
    z1 = get_package("z", "1.0")
    z2 = get_package("z", "2.0")
    z2.add_dependency(get_dependency("a", {"platform": "win32"}))
    z2.add_dependency(get_dependency("x", "2.0"))
    x1, x2 = get_package("x", "1.0"), get_package("x", "2.0")
    if keep_x:
        z1.add_dependency(get_dependency("x"))
    else:
        # The discarded path must not expose x1's conflicting requirements.
        x1.add_dependency(get_dependency("y", "1.0"))
        x1.add_dependency(get_dependency("y", "2.0"))
    for candidate in (a, z1, z2, x1, x2):
        repo.add_package(candidate)

    solver = Solver(package, pool, [], [x2] if keep_x else [], io)
    solved = solver.solve().get_solved_packages()

    assert solved.keys() == ({a, z1, x2} if keep_x else {a, z1})
    assert solved[a].markers[MAIN_GROUP] == parse_marker("sys_platform == 'linux'")
    assert solved[z1].markers[MAIN_GROUP].is_any()


def test_solver_drops_descendant_constraints_of_a_discarded_path(
    repo: Repository, package: ProjectPackage, pool: RepositoryPool, io: NullIO
) -> None:
    """Only z 2.0 reaches x through a on Windows. z 1.0 needs x only on Linux."""
    package.add_dependency(get_dependency("a", {"version": "1.0", "platform": "linux"}))
    package.add_dependency(get_dependency("z"))
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("x", {"platform": "win32"}))
    x = get_package("x", "1.0")
    x.add_dependency(get_dependency("y", {"version": "1.0", "platform": "win32"}))
    z1 = get_package("z", "1.0")
    z1.add_dependency(get_dependency("x", {"platform": "linux"}))
    z1.add_dependency(get_dependency("y"))
    z2 = get_package("z", "2.0")
    z2.add_dependency(get_dependency("a", {"platform": "win32"}))
    z2.add_dependency(get_dependency("y", "2.0"))
    y2 = get_package("y", "2.0")
    for candidate in (a, x, z1, z2, get_package("y", "1.0"), y2):
        repo.add_package(candidate)

    solved = Solver(package, pool, [], [y2], io).solve().get_solved_packages()

    assert solved.keys() == {a, x, z1, y2}
    assert solved[x].markers[MAIN_GROUP] == parse_marker("sys_platform == 'linux'")


def test_solver_propagates_unconditional_descendants_of_a_late_path(
    solver: Solver, repo: Repository, package: ProjectPackage, mocker: MockerFixture
) -> None:
    package.add_dependency(get_dependency("a", {"version": "1.0", "platform": "linux"}))
    package.add_dependency(get_dependency("b"))
    a, b, c = (get_package(name, "1.0") for name in "abc")
    a.add_dependency(get_dependency("p0", {"platform": "win32"}))
    b.add_dependency(get_dependency("c"))
    c.add_dependency(get_dependency("a", {"platform": "win32"}))
    chain = [get_package(f"p{i}", "1.0") for i in range(20)]
    for parent, child in itertools.pairwise(chain):
        parent.add_dependency(get_dependency(child.name))
    for candidate in (a, b, c, *chain):
        repo.add_package(candidate)
    checks = mocker.spy(solver.provider, "missed_requirements")

    solved = solver.solve().get_solved_packages()

    assert solved[chain[-1]].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'win32'"
    )
    assert checks.call_count < len(chain)


def test_solver_shares_a_later_path_across_versions_of_its_ancestors(
    solver: Solver, repo: Repository, package: ProjectPackage, mocker: MockerFixture
) -> None:
    """Every b -> c -> a path rules out the same newer releases of a."""
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(get_dependency("a", {"python": "<3.12"}))
    package.add_dependency(get_dependency("b"))
    a1 = get_package("a", "1.0")
    repo.add_package(a1)
    versions = range(2, 10)
    for i in versions:
        a, b, c = (get_package(name, f"{i}.0") for name in "abc")
        a.add_dependency(
            get_dependency("missing", {"version": "2.0", "python": ">=3.12"})
        )
        b.add_dependency(get_dependency("c"))
        c.add_dependency(get_dependency("a", {"python": ">=3.12"}))
        for candidate in (a, b, c):
            repo.add_package(candidate)

    complete = mocker.spy(solver.provider, "complete_package")
    solved = solver.solve().get_solved_packages()

    assert solved[a1].markers[MAIN_GROUP].is_any()
    assert complete.call_count < len(versions) ** 2


def test_solver_splits_when_later_path_needs_another_version(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    d 2.0 is first reached where its dependency on a does not apply, and later
    through c where it does. Since a 2.0 does not exist, d 1.0 must be chosen
    there, which needs a split.
    """
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(
        get_dependency(
            "d",
            {
                "version": "2.0",
                "markers": "sys_platform == 'linux' and python_version < '3.10'",
            },
        )
    )
    package.add_dependency(get_dependency("c", {"markers": "sys_platform != 'win32'"}))
    c = get_package("c", "1.0")
    c.add_dependency(get_dependency("d", {"markers": "sys_platform == 'darwin'"}))
    d1 = get_package("d", "1.0")
    d2 = get_package("d", "2.0")
    d2.add_dependency(
        get_dependency("a", {"version": "2.0", "markers": "python_version >= '3.10'"})
    )
    for candidate in (c, d1, d2):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved.keys() == {c, d1, d2}
    assert solved[d1].markers[MAIN_GROUP] == parse_marker(
        "sys_platform == 'darwin' and python_version >= '3.10'"
    )


def test_solver_unreachable_dependency_does_not_expose_self_conflicting_candidate(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    The dependency from g to x never applies. It must not cause a separate run
    for win32 in which g's constraint on a is missing, so that the solver aborts
    because of a 2.0, whose requirements contradict each other on win32.
    """
    package.add_dependency(get_dependency("a", "*"))
    package.add_dependency(get_dependency("g", {"platform": "linux"}))
    g = get_package("g", "1.0")
    g.add_dependency(get_dependency("a", "<2"))
    g.add_dependency(get_dependency("x", {"platform": "win32"}))
    a1 = get_package("a", "1.0")
    a2 = get_package("a", "2.0")
    for version in ("1.0", "2.0"):
        a2.add_dependency(
            get_dependency("t", {"version": version, "platform": "win32"})
        )
        repo.add_package(get_package("t", version))
    for candidate in (g, a1, a2, get_package("x", "1.0")):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved.keys() == {a1, g}
    assert solved[a1].markers[MAIN_GROUP].is_any()
    assert _platforms(solved[g].markers[MAIN_GROUP]) == {"linux"}


def test_solver_unreachable_dependency_does_not_cause_multiple_versions(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """The dependency from a to x never applies, so one version of leaf suffices."""
    package.add_dependency(get_dependency("a", {"platform": "linux"}))
    package.add_dependency(get_dependency("leaf", "*"))
    a = get_package("a", "1.0")
    a.add_dependency(get_dependency("leaf", "<2"))
    a.add_dependency(get_dependency("x", {"platform": "win32"}))
    leaf1 = get_package("leaf", "1.0")
    leaf2 = get_package("leaf", "2.0")
    for candidate in (a, leaf1, leaf2, get_package("x", "1.0")):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved.keys() == {a, leaf1}
    assert solved[leaf1].markers[MAIN_GROUP].is_any()


@pytest.mark.parametrize("extras", [[], ["foo"]])
def test_solver_keeps_base_package_of_package_with_extras_on_prerelease_python(
    solver: Solver, repo: Repository, package: ProjectPackage, extras: list[str]
) -> None:
    package.python_versions = ">=3.14"
    package.add_dependency(get_dependency("a", {"version": "*", "extras": extras}))
    a = get_package("a", "1.0")
    a.python_versions = ">=3.14.0"
    a.extras = {canonicalize_name("foo"): []}
    repo.add_package(a)

    env = MockEnv(
        (3, 14, 0, "candidate", 2), marker_env={"python_full_version": "3.14.0rc2"}
    )
    with solver.use_environment(env):
        solved = solver.solve().get_solved_packages()

    assert solved.keys() == {a}


def test_solver_does_not_split_for_python_constraint_of_package_with_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """a 2.0 has to be rejected because of its Python constraint without a split."""
    set_package_python_versions(solver.provider, ">=3.9")
    package.add_dependency(
        get_dependency(
            "a",
            {"version": "*", "extras": ["foo"], "markers": "python_version < '3.12'"},
        )
    )
    a1 = get_package("a", "1.0")
    a2 = get_package("a", "2.0")
    a2.python_versions = ">=3.12"
    for candidate in (a1, a2):
        candidate.extras = {canonicalize_name("foo"): []}
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved.keys() == {a1}
    assert solved[a1].markers[MAIN_GROUP] == parse_marker("python_version < '3.12'")
    assert solver._branches == []


def test_solver_duplicate_dependencies_with_overlapping_markers_simple(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(get_dependency("b", "1.0"))

    package_b = get_package("b", "1.0")
    dep_strings = [
        "a (>=1.0)",
        "a (>=1.1) ; python_version >= '3.7'",
        "a (<2.0) ; python_version < '3.8'",
        "a (!=1.2) ; python_version == '3.7'",
    ]
    deps = [Dependency.create_from_pep_508(dep) for dep in dep_strings]
    for dep in deps:
        package_b.add_dependency(dep)

    package_a09 = get_package("a", "0.9")
    package_a10 = get_package("a", "1.0")
    package_a11 = get_package("a", "1.1")
    package_a12 = get_package("a", "1.2")
    package_a20 = get_package("a", "2.0")

    package_a11.python_versions = ">=3.7"
    package_a12.python_versions = ">=3.7"
    package_a20.python_versions = ">=3.7"

    repo.add_package(package_a09)
    repo.add_package(package_a10)
    repo.add_package(package_a11)
    repo.add_package(package_a12)
    repo.add_package(package_a20)
    repo.add_package(package_b)

    transaction = solver.solve()
    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a10},
            {"job": "install", "package": package_a11},
            {"job": "install", "package": package_a20},
            {"job": "install", "package": package_b},
        ],
    )
    package_b_requires = {dep.to_pep_508() for dep in ops[-1].package.requires}
    assert package_b_requires == {
        'a (>=1.0,<2.0) ; python_version < "3.7"',
        'a (>=1.1,!=1.2,<2.0) ; python_version == "3.7"',
        'a (>=1.1) ; python_version >= "3.8"',
    }


def test_solver_duplicate_dependencies_with_overlapping_markers_complex(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    Dependencies with overlapping markers from
    https://pypi.org/project/opencv-python/4.6.0.66/
    """
    package.add_dependency(get_dependency("opencv", "4.6.0.66"))

    opencv_package = get_package("opencv", "4.6.0.66")
    dep_strings = [
        "numpy (>=1.13.3) ; python_version < '3.7'",
        "numpy (>=1.21.2) ; python_version >= '3.10'",
        (
            "numpy (>=1.21.2) ; python_version >= '3.6' "
            "and platform_system == 'Darwin' and platform_machine == 'arm64'"
        ),
        (
            "numpy (>=1.19.3) ; python_version >= '3.6' "
            "and platform_system == 'Linux' and platform_machine == 'aarch64'"
        ),
        "numpy (>=1.14.5) ; python_version >= '3.7'",
        "numpy (>=1.17.3) ; python_version >= '3.8'",
        "numpy (>=1.19.3) ; python_version >= '3.9'",
    ]
    deps = [Dependency.create_from_pep_508(dep) for dep in dep_strings]
    for dep in deps:
        opencv_package.add_dependency(dep)

    for version in ("1.13.3", "1.21.2", "1.19.3", "1.14.5", "1.17.3"):
        repo.add_package(get_package("numpy", version))
    repo.add_package(opencv_package)

    transaction = solver.solve()
    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": get_package("numpy", "1.21.2")},
            {"job": "install", "package": opencv_package},
        ],
    )

    def get_markers(dependencies: Iterable[Dependency]) -> dict[str, BaseMarker]:
        return {str(dep.constraint): dep.marker for dep in dependencies}

    opencv_requires = ops[-1].package.requires
    opencv_markers = get_markers(opencv_requires)

    assert len(opencv_markers) == len(opencv_requires)
    assert {dep.name for dep in opencv_requires} == {"numpy"}
    assert set(opencv_markers) == {
        ">=1.21.2",
        ">=1.19.3",
        ">=1.17.3",
        ">=1.14.5",
        ">=1.13.3",
    }
    assert get_marker_structure(opencv_markers[">=1.21.2"]) == get_marker_structure(
        parse_marker(
            ' platform_system == "Darwin" and platform_machine == "arm64"'
            ' and python_version >= "3.6" or python_version >= "3.10"'
        )
    )
    assert get_marker_structure(opencv_markers[">=1.19.3"]) == get_marker_structure(
        parse_marker(
            'python_version >= "3.6" and python_version < "3.10"'
            ' and platform_system == "Linux" and platform_machine == "aarch64"'
            ' or python_version == "3.9" and platform_machine != "arm64"'
            ' or python_version == "3.9" and platform_system != "Darwin"'
        )
    )
    assert get_marker_structure(opencv_markers[">=1.17.3"]) == get_marker_structure(
        parse_marker(
            'python_version == "3.8"'
            ' and (platform_system != "Darwin" or platform_machine != "arm64")'
            ' and (platform_system != "Linux" or platform_machine != "aarch64")'
        )
    )
    assert get_marker_structure(opencv_markers[">=1.14.5"]) == get_marker_structure(
        parse_marker(
            'python_version == "3.7"'
            ' and (platform_system != "Darwin" or platform_machine != "arm64")'
            ' and (platform_system != "Linux" or platform_machine != "aarch64")'
        )
    )
    assert get_marker_structure(opencv_markers[">=1.13.3"]) == get_marker_structure(
        parse_marker(
            'python_version < "3.7"'
            ' and (python_version < "3.6" or platform_system != "Darwin"'
            ' or platform_machine != "arm64") and (python_version < "3.6"'
            ' or platform_system != "Linux" or platform_machine != "aarch64")'
        )
    )


def test_duplicate_path_dependencies(
    solver: Solver,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    set_package_python_versions(solver.provider, "^3.7")
    project_dir = shutil.copytree(
        fixture_dir("with_conditional_path_deps"), tmp_path / "project"
    )

    path1 = (project_dir / "demo_one").as_posix()
    demo1 = Package("demo", "1.2.3", source_type="directory", source_url=path1)
    package.add_dependency(
        Factory.create_dependency(
            "demo", {"path": path1, "markers": "sys_platform == 'linux'"}
        )
    )

    path2 = (project_dir / "demo_two").as_posix()
    demo2 = Package("demo", "1.2.3", source_type="directory", source_url=path2)
    package.add_dependency(
        Factory.create_dependency(
            "demo", {"path": path2, "markers": "sys_platform == 'win32'"}
        )
    )

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": demo1},
            {"job": "install", "package": demo2},
        ],
    )


def test_duplicate_path_dependencies_same_path(
    solver: Solver,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    set_package_python_versions(solver.provider, "^3.7")
    project_dir = shutil.copytree(
        fixture_dir("with_conditional_path_deps"), tmp_path / "project"
    )

    path1 = (project_dir / "demo_one").as_posix()
    demo1 = Package("demo", "1.2.3", source_type="directory", source_url=path1)
    package.add_dependency(
        Factory.create_dependency(
            "demo", {"path": path1, "markers": "sys_platform == 'linux'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "demo", {"path": path1, "markers": "sys_platform == 'win32'"}
        )
    )

    transaction = solver.solve()

    check_solver_result(transaction, [{"job": "install", "package": demo1}])


def test_solver_fails_if_dependency_name_does_not_match_package(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        Factory.create_dependency(
            "my-demo", {"git": "https://github.com/demo/demo.git"}
        )
    )

    with pytest.raises(RuntimeError):
        solver.solve()


def test_solver_does_not_get_stuck_in_recursion_on_circular_dependency(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package_a = get_package("A", "1.0")
    package_a.add_dependency(Factory.create_dependency("B", "^1.0"))
    package_b = get_package("B", "1.0")
    package_b.add_dependency(Factory.create_dependency("C", "^1.0"))
    package_c = get_package("C", "1.0")
    package_c.add_dependency(Factory.create_dependency("B", "^1.0"))

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)

    package.add_dependency(Factory.create_dependency("A", "^1.0"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_can_resolve_git_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )

    transaction = solver.solve()

    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    ops = check_solver_result(
        transaction,
        [{"job": "install", "package": pendulum}, {"job": "install", "package": demo}],
    )

    op = ops[1]

    assert op.package.source_type == "git"
    assert op.package.source_reference == DEFAULT_SOURCE_REF
    assert op.package.source_resolved_reference is not None
    assert op.package.source_resolved_reference.startswith("9cf87a2")


@pytest.mark.parametrize("transitive", [False, True])
def test_solver_rejects_direct_origin_with_unsatisfied_constraint(
    solver: Solver, repo: Repository, package: ProjectPackage, transitive: bool
) -> None:
    # The version of the package in the git repository is 0.1.2.
    demo = Factory.create_dependency(
        "demo", {"git": "https://github.com/demo/demo.git"}
    ).with_constraint(">=2")
    repo.add_package(get_package("pendulum", "2.0.3"))
    if transitive:
        parent = get_package("parent", "1.0")
        parent.add_dependency(demo)
        repo.add_package(parent)
        package.add_dependency(get_dependency("parent"))
    else:
        package.add_dependency(demo)

    with pytest.raises(SolverProblemError, match=r"demo \(>=2\) @ git"):
        solver.solve()


def test_solver_can_resolve_git_dependencies_with_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    package.add_dependency(
        Factory.create_dependency(
            "demo", {"git": "https://github.com/demo/demo.git", "extras": ["foo"]}
        )
    )

    transaction = solver.solve()

    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": cleo},
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo},
        ],
    )


@pytest.mark.parametrize(
    "ref",
    [{"branch": "a-branch"}, {"tag": "a-tag"}, {"rev": "9cf8"}],
    ids=["branch", "tag", "rev"],
)
def test_solver_can_resolve_git_dependencies_with_ref(
    solver: Solver, repo: Repository, package: ProjectPackage, ref: dict[str, str]
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=ref[next(iter(ref.keys()))],
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    assert demo.source_type is not None
    assert demo.source_url is not None
    git_config = {demo.source_type: demo.source_url}
    git_config.update(ref)
    package.add_dependency(Factory.create_dependency("demo", git_config))

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [{"job": "install", "package": pendulum}, {"job": "install", "package": demo}],
    )

    op = ops[1]

    assert op.package.source_type == "git"
    assert op.package.source_reference == ref[next(iter(ref.keys()))]
    assert op.package.source_resolved_reference is not None
    assert op.package.source_resolved_reference.startswith("9cf87a2")


def test_solver_does_not_trigger_conflict_for_python_constraint_if_python_requirement_is_compatible(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.4")
    package.add_dependency(
        Factory.create_dependency("A", {"version": "^1.0", "python": "^3.6"})
    )

    package_a = get_package("A", "1.0.0")
    package_a.python_versions = ">=3.6"

    repo.add_package(package_a)

    transaction = solver.solve()

    check_solver_result(transaction, [{"job": "install", "package": package_a}])


def test_solver_does_not_trigger_conflict_for_python_constraint_if_python_requirement_is_compatible_multiple(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.4")
    package.add_dependency(
        Factory.create_dependency("A", {"version": "^1.0", "python": "^3.6"})
    )
    package.add_dependency(
        Factory.create_dependency("B", {"version": "^1.0", "python": "^3.5.3"})
    )

    package_a = get_package("A", "1.0.0")
    package_a.python_versions = ">=3.6"
    package_a.add_dependency(Factory.create_dependency("B", "^1.0"))

    package_b = get_package("B", "1.0.0")
    package_b.python_versions = ">=3.5.3"

    repo.add_package(package_a)
    repo.add_package(package_b)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_triggers_conflict_for_dependency_python_not_fully_compatible_with_package_python(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.4")
    package.add_dependency(
        Factory.create_dependency("A", {"version": "^1.0", "python": "^3.5"})
    )

    package_a = get_package("A", "1.0.0")
    package_a.python_versions = ">=3.6"

    repo.add_package(package_a)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_finds_compatible_package_for_dependency_python_not_fully_compatible_with_package_python(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.4")
    package.add_dependency(
        Factory.create_dependency("A", {"version": "^1.0", "python": "^3.5"})
    )

    package_a101 = get_package("A", "1.0.1")
    package_a101.python_versions = ">=3.6"

    package_a100 = get_package("A", "1.0.0")
    package_a100.python_versions = ">=3.5"

    repo.add_package(package_a100)
    repo.add_package(package_a101)

    transaction = solver.solve()

    check_solver_result(transaction, [{"job": "install", "package": package_a100}])


def test_solver_does_not_trigger_new_resolution_on_duplicate_dependencies_if_only_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    dep1 = Dependency.create_from_pep_508('B (>=1.0); extra == "foo"')
    dep1.activate()
    dep2 = Dependency.create_from_pep_508('B (>=2.0); extra == "bar"')
    dep2.activate()

    package.add_dependency(
        Factory.create_dependency("A", {"version": "^1.0", "extras": ["foo", "bar"]})
    )

    package_a = get_package("A", "1.0.0")
    package_a.extras = {
        canonicalize_name("foo"): [dep1],
        canonicalize_name("bar"): [dep2],
    }
    package_a.add_dependency(dep1)
    package_a.add_dependency(dep2)

    package_b2 = get_package("B", "2.0.0")
    package_b1 = get_package("B", "1.0.0")

    repo.add_package(package_a)
    repo.add_package(package_b1)
    repo.add_package(package_b2)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b2},
            {"job": "install", "package": package_a},
        ],
    )

    assert str(ops[0].package.marker) == ""
    assert str(ops[1].package.marker) == ""


def test_solver_does_not_raise_conflict_for_locked_conditional_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.4")
    dependency_a = Factory.create_dependency("A", {"version": "^1.0", "python": "^3.6"})
    package.add_dependency(dependency_a)
    package.add_dependency(Factory.create_dependency("B", "^1.0"))

    package_a = get_package("A", "1.0.0")
    package_a.python_versions = ">=3.6"
    package_a.marker = parse_marker(
        'python_version >= "3.6" and python_version < "4.0"'
    )

    package_b = get_package("B", "1.0.0")

    repo.add_package(package_a)
    repo.add_package(package_b)

    dep_package_a = DependencyPackage(dependency_a, package_a)
    solver.provider._locked = {canonicalize_name("A"): [dep_package_a]}
    transaction = solver.solve(use_latest=[package_b.name])

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_returns_extras_if_requested_in_dependencies_and_not_in_root_package(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))
    package.add_dependency(Factory.create_dependency("C", "*"))

    package_a = get_package("A", "1.0")
    package_b = get_package("B", "1.0")
    package_c = get_package("C", "1.0")
    package_d = get_package("D", "1.0")

    package_b.add_dependency(
        Factory.create_dependency("C", {"version": "^1.0", "extras": ["foo"]})
    )

    package_c.add_dependency(
        Factory.create_dependency("D", {"version": "^1.0", "optional": True})
    )
    package_c.extras = {
        canonicalize_name("foo"): [Factory.create_dependency("D", "^1.0")]
    }

    repo.add_package(package_a)
    repo.add_package(package_b)
    repo.add_package(package_c)
    repo.add_package(package_d)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_d},
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b},
        ],
    )


def test_solver_should_not_resolve_prerelease_version_if_not_requested(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("A", "~1.8.0"))
    package.add_dependency(Factory.create_dependency("B", "^0.5.0"))

    package_a185 = get_package("A", "1.8.5")
    package_a19b1 = get_package("A", "1.9b1")
    package_b = get_package("B", "0.5.0")
    package_b.add_dependency(Factory.create_dependency("A", ">=1.9b1"))

    repo.add_package(package_a185)
    repo.add_package(package_a19b1)
    repo.add_package(package_b)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_ignores_dependencies_with_incompatible_python_full_version_marker(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "^3.6")
    package.add_dependency(Factory.create_dependency("A", "^1.0"))
    package.add_dependency(Factory.create_dependency("B", "^2.0"))

    package_a = get_package("A", "1.0.0")
    package_a.add_dependency(
        Dependency.create_from_pep_508(
            'B (<2.0); platform_python_implementation == "PyPy" and python_full_version'
            ' < "2.7.9"'
        )
    )

    package_b200 = get_package("B", "2.0.0")
    package_b100 = get_package("B", "1.0.0")

    repo.add_package(package_a)
    repo.add_package(package_b100)
    repo.add_package(package_b200)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a},
            {"job": "install", "package": package_b200},
        ],
    )


def test_solver_git_dependencies_update(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    demo_installed = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference="123456",
    )
    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )

    solver = Solver(package, pool, [demo_installed], [], io)
    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": pendulum},
            {"job": "update", "from": demo_installed, "to": demo},
        ],
    )

    op = ops[1]

    assert op.job_type == "update"
    assert isinstance(op, Update)
    assert op.package.source_type == "git"
    assert op.package.source_reference == DEFAULT_SOURCE_REF
    assert op.package.source_resolved_reference is not None
    assert op.package.source_resolved_reference.startswith("9cf87a2")
    assert op.initial_package.source_resolved_reference == "123456"


def test_solver_git_dependencies_update_skipped(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference="master",
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )

    solver = Solver(package, pool, [demo], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo, "skipped": True},
        ],
    )


def test_solver_git_dependencies_short_hash_update_skipped(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    demo = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=MOCK_DEFAULT_GIT_REVISION,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    package.add_dependency(
        Factory.create_dependency(
            "demo", {"git": "https://github.com/demo/demo.git", "rev": "9cf87a2"}
        )
    )

    solver = Solver(package, pool, [demo], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": pendulum},
            {
                "job": "install",
                "package": Package(
                    "demo",
                    "0.1.2",
                    source_type="git",
                    source_url="https://github.com/demo/demo.git",
                    source_reference=MOCK_DEFAULT_GIT_REVISION,
                    source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
                ),
                "skipped": True,
            },
        ],
    )


def test_solver_can_resolve_directory_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    repo.add_package(pendulum)

    project_dir = shutil.copytree(
        fixture_dir("git") / "github.com" / "demo" / "demo",
        tmp_path / "project",
    )
    path = project_dir.as_posix()

    package.add_dependency(Factory.create_dependency("demo", {"path": path}))

    transaction = solver.solve()

    demo = Package("demo", "0.1.2", source_type="directory", source_url=path)

    ops = check_solver_result(
        transaction,
        [{"job": "install", "package": pendulum}, {"job": "install", "package": demo}],
    )

    op = ops[1]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.2"
    assert op.package.source_type == "directory"
    assert op.package.source_url == path


def test_solver_can_resolve_directory_dependencies_nested_editable(
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    fixture_dir: FixtureDirGetter,
) -> None:
    base = fixture_dir("project_with_nested_local")
    poetry = Factory().create_poetry(cwd=base)
    package = poetry.package

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "quix",
                    "1.2.3",
                    source_type="directory",
                    source_url=(base / "quix").as_posix(),
                ),
                "skipped": False,
            },
            {
                "job": "install",
                "package": Package(
                    "bar",
                    "1.2.3",
                    source_type="directory",
                    source_url=(base / "bar").as_posix(),
                ),
                "skipped": False,
            },
            {
                "job": "install",
                "package": Package(
                    "foo",
                    "1.2.3",
                    source_type="directory",
                    source_url=(base / "foo").as_posix(),
                ),
                "skipped": False,
            },
        ],
    )

    for op in ops:
        assert op.package.source_type == "directory"
        assert op.package.develop is True


def test_solver_can_resolve_directory_dependencies_with_extras(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    project_dir = shutil.copytree(
        fixture_dir("git") / "github.com" / "demo" / "demo",
        tmp_path / "project",
    )
    path = project_dir.as_posix()

    package.add_dependency(
        Factory.create_dependency("demo", {"path": path, "extras": ["foo"]})
    )

    transaction = solver.solve()

    demo = Package("demo", "0.1.2", source_type="directory", source_url=path)

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": cleo},
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo},
        ],
    )

    op = ops[2]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.2"
    assert op.package.source_type == "directory"
    assert op.package.source_url == path


def test_solver_can_resolve_sdist_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    repo.add_package(pendulum)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    path = shutil.copy(fixture_dir("distributions") / "demo-0.1.0.tar.gz", project_dir)
    path = Path(path).as_posix()

    package.add_dependency(Factory.create_dependency("demo", {"path": path}))

    transaction = solver.solve()

    demo = Package("demo", "0.1.0", source_type="file", source_url=path)

    ops = check_solver_result(
        transaction,
        [{"job": "install", "package": pendulum}, {"job": "install", "package": demo}],
    )

    op = ops[1]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.0"
    assert op.package.source_type == "file"
    assert op.package.source_url == path


def test_solver_can_resolve_sdist_dependencies_with_extras(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    path = shutil.copy(fixture_dir("distributions") / "demo-0.1.0.tar.gz", project_dir)
    path = Path(path).as_posix()

    package.add_dependency(
        Factory.create_dependency("demo", {"path": path, "extras": ["foo"]})
    )

    transaction = solver.solve()

    demo = Package("demo", "0.1.0", source_type="file", source_url=path)

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": cleo},
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo},
        ],
    )

    op = ops[2]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.0"
    assert op.package.source_type == "file"
    assert op.package.source_url == path


def test_solver_can_resolve_wheel_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    repo.add_package(pendulum)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    path = shutil.copy(
        fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl", project_dir
    )
    path = Path(path).as_posix()

    package.add_dependency(Factory.create_dependency("demo", {"path": path}))

    transaction = solver.solve()

    demo = Package("demo", "0.1.0", source_type="file", source_url=path)

    ops = check_solver_result(
        transaction,
        [{"job": "install", "package": pendulum}, {"job": "install", "package": demo}],
    )

    op = ops[1]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.0"
    assert op.package.source_type == "file"
    assert op.package.source_url == path


def test_solver_can_resolve_wheel_dependencies_with_extras(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    cleo = get_package("cleo", "1.0.0")
    repo.add_package(pendulum)
    repo.add_package(cleo)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    path = shutil.copy(
        fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl", project_dir
    )
    path = Path(path).as_posix()

    package.add_dependency(
        Factory.create_dependency("demo", {"path": path, "extras": ["foo"]})
    )

    transaction = solver.solve()

    demo = Package("demo", "0.1.0", source_type="file", source_url=path)

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": cleo},
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo},
        ],
    )

    op = ops[2]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.0"
    assert op.package.source_type == "file"
    assert op.package.source_url == path


def test_solver_can_solve_with_legacy_repository_using_proper_dists(
    package: ProjectPackage, io: NullIO, legacy_repository: LegacyRepository
) -> None:
    repo = legacy_repository
    pool = RepositoryPool([repo])

    solver = Solver(package, pool, [], [], io)

    package.add_dependency(Factory.create_dependency("isort", "4.3.4"))

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "futures",
                    "3.2.0",
                    source_type="legacy",
                    source_url=repo.url,
                    source_reference=repo.name,
                ),
            },
            {
                "job": "install",
                "package": Package(
                    "isort",
                    "4.3.4",
                    source_type="legacy",
                    source_url=repo.url,
                    source_reference=repo.name,
                ),
            },
        ],
    )

    futures = ops[0].package
    assert futures.python_versions == ">=2.6, <3"


def test_solver_can_solve_with_legacy_repository_using_proper_python_compatible_dists(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
) -> None:
    package.python_versions = "^3.7"

    repo = legacy_repository
    pool = RepositoryPool([repo])

    solver = Solver(package, pool, [], [], io)

    package.add_dependency(Factory.create_dependency("isort", "4.3.4"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "isort",
                    "4.3.4",
                    source_type="legacy",
                    source_url=repo.url,
                    source_reference=repo.name,
                ),
            }
        ],
    )


def test_solver_skips_invalid_versions(
    package: ProjectPackage, io: NullIO, pypi_repository: PyPiRepository
) -> None:
    package.python_versions = "^3.9"

    pool = RepositoryPool([pypi_repository])

    solver = Solver(package, pool, [], [], io)

    package.add_dependency(Factory.create_dependency("six-unknown-version", "^1.11"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [{"job": "install", "package": get_package("six-unknown-version", "1.11.0")}],
    )


def test_multiple_constraints_on_root(
    package: ProjectPackage, solver: Solver, repo: Repository
) -> None:
    package.add_dependency(
        Factory.create_dependency("foo", {"version": "^1.0", "python": "^2.7"})
    )
    package.add_dependency(
        Factory.create_dependency("foo", {"version": "^2.0", "python": "^3.7"})
    )

    foo15 = get_package("foo", "1.5.0")
    foo25 = get_package("foo", "2.5.0")

    repo.add_package(foo15)
    repo.add_package(foo25)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [{"job": "install", "package": foo15}, {"job": "install", "package": foo25}],
    )


def test_solver_chooses_most_recent_version_amongst_repositories(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    package.python_versions = "^3.7"
    package.add_dependency(Factory.create_dependency("tomlkit", {"version": "^0.5"}))

    pool = RepositoryPool([legacy_repository, pypi_repository])

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction, [{"job": "install", "package": get_package("tomlkit", "0.5.3")}]
    )

    assert ops[0].package.source_type is None
    assert ops[0].package.source_url is None


def test_solver_chooses_from_correct_repository_if_forced(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    package.python_versions = "^3.7"
    package.add_dependency(
        Factory.create_dependency("tomlkit", {"version": "^0.5", "source": "legacy"})
    )

    pool = RepositoryPool([legacy_repository, pypi_repository])

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "tomlkit",
                    "0.5.2",
                    source_type="legacy",
                    source_url=legacy_repository.url,
                    source_reference=legacy_repository.name,
                ),
            }
        ],
    )

    assert ops[0].package.source_url == legacy_repository.url


@pytest.mark.parametrize("project_dependencies", [True, False])
def test_solver_chooses_from_correct_repository_if_forced_and_transitive_dependency(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
    project_dependencies: bool,
) -> None:
    package.python_versions = "^3.7"
    if project_dependencies:
        main_group = DependencyGroup(MAIN_GROUP)
        package.add_dependency_group(main_group)
        main_group.add_dependency(Factory.create_dependency("foo", "^1.0"))
        main_group.add_dependency(Factory.create_dependency("tomlkit", "^0.5"))
        main_group.add_poetry_dependency(
            Factory.create_dependency("tomlkit", {"source": "legacy"})
        )
    else:
        package.add_dependency(Factory.create_dependency("foo", "^1.0"))
        package.add_dependency(
            Factory.create_dependency(
                "tomlkit", {"version": "^0.5", "source": "legacy"}
            )
        )

    repo = Repository("repo")
    foo = get_package("foo", "1.0.0")
    foo.add_dependency(Factory.create_dependency("tomlkit", "^0.5.0"))
    repo.add_package(foo)

    pool = RepositoryPool([legacy_repository, repo, pypi_repository])

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "tomlkit",
                    "0.5.2",
                    source_type="legacy",
                    source_url=legacy_repository.url,
                    source_reference="legacy",
                ),
            },
            {"job": "install", "package": foo},
        ],
    )

    assert ops[0].package.source_url == legacy_repository.url

    assert ops[1].package.source_type is None
    assert ops[1].package.source_url is None


def test_solver_does_not_choose_from_supplemental_repository_by_default(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    package.python_versions = "^3.7"
    package.add_dependency(Factory.create_dependency("clikit", {"version": "^0.2.0"}))

    pool = RepositoryPool()
    pool.add_repository(pypi_repository, priority=Priority.SUPPLEMENTAL)
    pool.add_repository(legacy_repository)

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "pastel",
                    "0.1.0",
                    source_type="legacy",
                    source_url=legacy_repository.url,
                    source_reference="legacy",
                ),
            },
            {"job": "install", "package": get_package("pylev", "1.3.0")},
            {
                "job": "install",
                "package": Package(
                    "clikit",
                    "0.2.4",
                    source_type="legacy",
                    source_url=legacy_repository.url,
                    source_reference="legacy",
                ),
            },
        ],
    )

    assert ops[0].package.source_url == legacy_repository.url
    assert ops[1].package.source_type is None
    assert ops[1].package.source_url is None
    assert ops[2].package.source_url == legacy_repository.url


def test_solver_chooses_from_supplemental_if_explicit(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    package.python_versions = "^3.7"
    package.add_dependency(
        Factory.create_dependency("clikit", {"version": "^0.2.0", "source": "PyPI"})
    )

    pool = RepositoryPool()
    pool.add_repository(pypi_repository, priority=Priority.SUPPLEMENTAL)
    pool.add_repository(legacy_repository)

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {
                "job": "install",
                "package": Package(
                    "pastel",
                    "0.1.0",
                    source_type="legacy",
                    source_url=legacy_repository.url,
                    source_reference="legacy",
                ),
            },
            {"job": "install", "package": get_package("pylev", "1.3.0")},
            {"job": "install", "package": get_package("clikit", "0.2.4")},
        ],
    )

    assert ops[0].package.source_url == legacy_repository.url
    assert ops[1].package.source_type is None
    assert ops[1].package.source_url is None
    assert ops[2].package.source_type is None
    assert ops[2].package.source_url is None


def test_solver_does_not_choose_from_explicit_repository(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    package.python_versions = "^3.7"
    package.add_dependency(Factory.create_dependency("attrs", {"version": "^17.4.0"}))

    pool = RepositoryPool()
    pool.add_repository(pypi_repository, priority=Priority.EXPLICIT)
    pool.add_repository(legacy_repository)

    solver = Solver(package, pool, [], [], io)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_chooses_direct_dependency_from_explicit_if_explicit(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    package.python_versions = "^3.7"
    package.add_dependency(
        Factory.create_dependency("pylev", {"version": "^1.2.0", "source": "PyPI"})
    )

    pool = RepositoryPool()
    pool.add_repository(pypi_repository, priority=Priority.EXPLICIT)
    pool.add_repository(legacy_repository)

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": get_package("pylev", "1.3.0")},
        ],
    )

    assert ops[0].package.source_type is None
    assert ops[0].package.source_url is None


def test_solver_ignores_explicit_repo_for_transitive_dependencies(
    package: ProjectPackage,
    io: NullIO,
    legacy_repository: LegacyRepository,
    pypi_repository: PyPiRepository,
) -> None:
    # clikit depends on pylev, which is in pypi_repository (explicit) but not in
    # legacy_repository
    package.python_versions = "^3.7"
    package.add_dependency(
        Factory.create_dependency("clikit", {"version": "^0.2.0", "source": "PyPI"})
    )

    pool = RepositoryPool()
    pool.add_repository(pypi_repository, priority=Priority.EXPLICIT)
    pool.add_repository(legacy_repository)

    solver = Solver(package, pool, [], [], io)

    with pytest.raises(SolverProblemError):
        solver.solve()


@pytest.mark.parametrize(
    ("lib_versions", "other_versions"),
    [
        # number of versions influences which dependency is resolved first
        (["1.0", "2.0"], ["1.0", "1.1", "2.0"]),  # more other than lib
        (["1.0", "1.1", "2.0"], ["1.0", "2.0"]),  # more lib than other
    ],
)
def test_direct_dependency_with_extras_from_explicit_and_transitive_dependency(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    lib_versions: list[str],
    other_versions: list[str],
) -> None:
    """
    The root package depends on "lib[extra]" and "other", both with an explicit source.
    "other" depends on "lib" (without an extra and of course without an explicit source
    because explicit sources can only be defined in the root package).

    If "other" is resolved before "lib[extra]", the solver must not try to fetch "lib"
    from the default source but from the explicit source defined for "lib[extra]".
    """
    package.add_dependency(
        Factory.create_dependency(
            "lib", {"version": ">=1.0", "extras": ["extra"], "source": "explicit"}
        )
    )
    package.add_dependency(
        Factory.create_dependency("other", {"version": ">=1.0", "source": "explicit"})
    )

    explicit_repo = Repository("explicit")
    pool.add_repository(explicit_repo, priority=Priority.EXPLICIT)

    package_extra = get_package("extra", "1.0")
    repo.add_package(package_extra)  # extra only in default repo

    for version in lib_versions:
        package_lib = Package(
            "lib", version, source_type="legacy", source_reference="explicit"
        )

        dep_extra = get_dependency("extra", ">=1.0")
        package_lib.add_dependency(
            Factory.create_dependency("extra", {"version": ">=1.0", "optional": True})
        )
        package_lib.extras = {canonicalize_name("extra"): [dep_extra]}

        explicit_repo.add_package(package_lib)  # lib only in explicit repo

    for version in other_versions:
        package_other = Package(
            "other", version, source_type="legacy", source_reference="explicit"
        )
        package_other.add_dependency(Factory.create_dependency("lib", ">=1.0"))
        explicit_repo.add_package(package_other)  # other only in explicit repo

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    expected_lib = Package(
        "lib", "2.0", source_type="legacy", source_reference="explicit"
    )
    expected_other = Package(
        "other", "2.0", source_type="legacy", source_reference="explicit"
    )
    check_solver_result(
        transaction,
        [
            {"job": "install", "package": get_package("extra", "1.0")},
            {"job": "install", "package": expected_lib},
            {"job": "install", "package": expected_other},
        ],
    )


@pytest.mark.parametrize(
    ("lib_versions", "other_versions"),
    [
        # number of versions influences which dependency is resolved first
        (["1.0", "2.0"], ["1.0", "1.1", "2.0"]),  # more other than lib
        (["1.0", "1.1", "2.0"], ["1.0", "2.0"]),  # more lib than other
    ],
)
def test_direct_dependency_with_extras_from_explicit_and_transitive_dependency2(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    lib_versions: list[str],
    other_versions: list[str],
) -> None:
    """
    The root package depends on "lib[extra]" and "other", both with an explicit source.
    "other" depends on "lib[other-extra]" (with another extra and of course without an
    explicit source because explicit sources can only be defined in the root package).

    The solver must not try to fetch "lib[other-extra]" from the default source
    but from the explicit source defined for "lib[extra]".
    """
    package.add_dependency(
        Factory.create_dependency(
            "lib", {"version": ">=1.0", "extras": ["extra"], "source": "explicit"}
        )
    )
    package.add_dependency(
        Factory.create_dependency("other", {"version": ">=1.0", "source": "explicit"})
    )

    explicit_repo = Repository("explicit")
    pool.add_repository(explicit_repo, priority=Priority.EXPLICIT)

    package_extra = get_package("extra", "1.0")
    repo.add_package(package_extra)  # extra only in default repo
    package_other_extra = get_package("other-extra", "1.0")
    repo.add_package(package_other_extra)  # extra only in default repo

    for version in lib_versions:
        package_lib = Package(
            "lib", version, source_type="legacy", source_reference="explicit"
        )

        dep_extra = get_dependency("extra", ">=1.0")
        package_lib.add_dependency(
            Factory.create_dependency("extra", {"version": ">=1.0", "optional": True})
        )

        dep_other_extra = get_dependency("other-extra", ">=1.0")
        package_lib.add_dependency(
            Factory.create_dependency(
                "other-extra", {"version": ">=1.0", "optional": True}
            )
        )
        package_lib.extras = {
            canonicalize_name("extra"): [dep_extra],
            canonicalize_name("other-extra"): [dep_other_extra],
        }

        explicit_repo.add_package(package_lib)  # lib only in explicit repo

    for version in other_versions:
        package_other = Package(
            "other", version, source_type="legacy", source_reference="explicit"
        )
        package_other.add_dependency(
            Factory.create_dependency(
                "lib", {"version": ">=1.0", "extras": ["other-extra"]}
            )
        )
        explicit_repo.add_package(package_other)  # other only in explicit repo

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    expected_lib = Package(
        "lib", "2.0", source_type="legacy", source_reference="explicit"
    )
    expected_other = Package(
        "other", "2.0", source_type="legacy", source_reference="explicit"
    )
    check_solver_result(
        transaction,
        [
            {"job": "install", "package": get_package("other-extra", "1.0")},
            {"job": "install", "package": get_package("extra", "1.0")},
            {"job": "install", "package": expected_lib},
            {"job": "install", "package": expected_other},
        ],
    )


@pytest.mark.parametrize("locked", [False, True])
def test_multiple_constraints_explicit_source_transitive_locked_use_latest(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    locked: bool,
) -> None:
    """
    The root package depends on
     * lib[extra] == 1.0; sys_platform != "linux" with source=explicit1
     * lib[extra] == 2.0; sys_platform == "linux" with source=explicit2
     * other >= 1.0
    "other" depends on "lib" (without an extra and of course without an explicit source
    because explicit sources can only be defined in the root package).

    If only "other" is in use_latest (equivalent to "poetry update other"),
    the transitive dependency of "other" on "lib" is resolved before
    the direct dependency on "lib[extra]" (if packages have been locked before).
    We still have to make sure that the locked package is looked up in the explicit
    source although the DependencyCache is not used for locked packages,
    so we can't rely on it to propagate the correct source.
    """
    package.add_dependency(
        Factory.create_dependency(
            "lib",
            {
                "version": "1.0",
                "extras": ["extra"],
                "source": "explicit1",
                "markers": "sys_platform != 'linux'",
            },
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "lib",
            {
                "version": "2.0",
                "extras": ["extra"],
                "source": "explicit2",
                "markers": "sys_platform == 'linux'",
            },
        )
    )
    package.add_dependency(Factory.create_dependency("other", {"version": ">=1.0"}))

    explicit_repo1 = Repository("explicit1")
    pool.add_repository(explicit_repo1, priority=Priority.EXPLICIT)
    explicit_repo2 = Repository("explicit2")
    pool.add_repository(explicit_repo2, priority=Priority.EXPLICIT)

    dep_extra = get_dependency("extra", ">=1.0")
    dep_extra_opt = Factory.create_dependency(
        "extra", {"version": ">=1.0", "optional": True}
    )
    package_lib1 = Package(
        "lib", "1.0", source_type="legacy", source_reference="explicit1"
    )
    package_lib1.extras = {canonicalize_name("extra"): [dep_extra]}
    package_lib1.add_dependency(dep_extra_opt)
    explicit_repo1.add_package(package_lib1)
    package_lib2 = Package(
        "lib", "2.0", source_type="legacy", source_reference="explicit2"
    )
    package_lib2.extras = {canonicalize_name("extra"): [dep_extra]}
    package_lib2.add_dependency(dep_extra_opt)
    explicit_repo2.add_package(package_lib2)

    package_extra = Package("extra", "1.0")
    repo.add_package(package_extra)
    package_other = Package("other", "1.5")
    package_other.add_dependency(Factory.create_dependency("lib", ">=1.0"))
    repo.add_package(package_other)

    if locked:
        locked_packages = [package_extra, package_lib1, package_lib2, package_other]
        use_latest = [canonicalize_name("other")]
    else:
        locked_packages = []
        use_latest = None
    solver = Solver(package, pool, [], locked_packages, io)

    transaction = solver.solve(use_latest=use_latest)

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_extra},
            {"job": "install", "package": package_lib1},
            {"job": "install", "package": package_lib2},
            {"job": "install", "package": package_other},
        ],
    )
    assert ops[1].package.source_reference == "explicit1"
    assert ops[2].package.source_reference == "explicit2"


@pytest.mark.parametrize("locked", [False, True])
def test_multiple_constraints_incomplete_explicit_source_transitive_locked(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    locked: bool,
) -> None:
    """
    The root package depends on
     * lib == 1.0+cu ; sys_platform == "linux" with source=explicit
     * lib == 1.0 ; sys_platform == "darwin" with no explicit source
     * other >= 1.0
    "other" depends on "lib"

    Since the source for lib 1.0+cu has the priority "explicit",
    the default source must be chosen for lib 1.0.
    Since the multiple constraints are incomplete - they are only defined for linux
    and darwin, there is another hidden override that also requires lib via other.
    In this hidden override lib 1.0 from the default source must be chosen
    (because the other source has the priority "explicit").
    """
    package.add_dependency(
        Factory.create_dependency(
            "lib",
            {
                "version": "1.0+cu",
                "source": "explicit",
                "markers": "sys_platform == 'linux'",
            },
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "lib",
            {
                "version": "1.0",
                "markers": "sys_platform == 'darwin'",
            },
        )
    )
    package.add_dependency(Factory.create_dependency("other", {"version": ">=1.0"}))

    explicit_repo = Repository("explicit")
    pool.add_repository(explicit_repo, priority=Priority.EXPLICIT)

    package_lib_explicit = Package(
        "lib", "1.0+cu", source_type="legacy", source_reference="explicit"
    )
    explicit_repo.add_package(package_lib_explicit)
    package_lib_default = Package("lib", "1.0")
    repo.add_package(package_lib_default)

    package_other = Package("other", "1.5")
    package_other.add_dependency(Factory.create_dependency("lib", ">=1.0"))
    repo.add_package(package_other)

    if locked:
        # order does not matter because packages are sorted in the provider
        # (latest first) so that the package from the explicit source is preferred
        locked_packages = [package_lib_default, package_lib_explicit, package_other]
    else:
        locked_packages = []
    solver = Solver(package, pool, [], locked_packages, io)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_lib_default},
            {"job": "install", "package": package_lib_explicit},
            {"job": "install", "package": package_other},
        ],
    )


def test_solver_discards_packages_with_empty_markers(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
) -> None:
    package.python_versions = "~2.7 || ^3.4"
    package.add_dependency(
        Factory.create_dependency(
            "a", {"version": "^0.1.0", "markers": "python_version >= '3.4'"}
        )
    )

    package_a = get_package("a", "0.1.0")
    package_a.add_dependency(
        Factory.create_dependency(
            "b", {"version": "^0.1.0", "markers": "python_version < '3.2'"}
        )
    )
    package_a.add_dependency(Factory.create_dependency("c", "^0.2.0"))
    package_c = get_package("c", "0.2.0")
    repo.add_package(package_a)
    repo.add_package(package_c)

    solver = Solver(package, pool, [], [], io)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_does_not_raise_conflict_for_conditional_dev_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.5")
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "^1.0", "python": "~2.7"}, groups=["dev"]
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "^2.0", "python": "^3.5"}, groups=["dev"]
        )
    )

    package_a100 = get_package("A", "1.0.0")
    package_a200 = get_package("A", "2.0.0")

    repo.add_package(package_a100)
    repo.add_package(package_a200)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a100},
            {"job": "install", "package": package_a200},
        ],
    )


def test_solver_does_not_loop_indefinitely_on_duplicate_constraints_with_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.5")
    package.add_dependency(
        Factory.create_dependency(
            "requests", {"version": "^2.22.0", "extras": ["security"]}
        )
    )

    requests = get_package("requests", "2.22.0")
    requests.add_dependency(Factory.create_dependency("idna", ">=2.5,<2.9"))
    requests.add_dependency(
        Factory.create_dependency(
            "idna", {"version": ">=2.0.0", "markers": "extra == 'security'"}
        )
    )
    requests.extras = {
        canonicalize_name("security"): [get_dependency("idna", ">=2.0.0")]
    }
    idna = get_package("idna", "2.8")

    repo.add_package(requests)
    repo.add_package(idna)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [{"job": "install", "package": idna}, {"job": "install", "package": requests}],
    )


def test_solver_does_not_fail_with_locked_git_and_non_git_dependencies(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
) -> None:
    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )
    package.add_dependency(Factory.create_dependency("a", "^1.2.3"))

    git_package = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    repo.add_package(get_package("a", "1.2.3"))
    repo.add_package(Package("pendulum", "2.1.2"))

    installed = [git_package]
    locked = [get_package("a", "1.2.3"), git_package]

    solver = Solver(package, pool, installed, locked, io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": get_package("a", "1.2.3")},
            {"job": "install", "package": git_package, "skipped": True},
        ],
    )


def test_ignore_python_constraint_no_overlap_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    pytest = get_package("demo", "1.0.0")
    pytest.add_dependency(
        Factory.create_dependency(
            "configparser", {"version": "^1.2.3", "python": "<3.2"}
        )
    )

    package.add_dependency(
        Factory.create_dependency("demo", {"version": "^1.0.0", "python": "^3.6"})
    )

    repo.add_package(pytest)
    repo.add_package(get_package("configparser", "1.2.3"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [{"job": "install", "package": pytest}],
    )


def test_solver_should_not_go_into_an_infinite_loop_on_duplicate_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.5")
    package.add_dependency(Factory.create_dependency("A", "^1.0"))

    package_a = get_package("A", "1.0.0")
    package_a.add_dependency(Factory.create_dependency("B", "*"))
    package_a.add_dependency(
        Factory.create_dependency(
            "B", {"version": "^1.0", "markers": "implementation_name == 'pypy'"}
        )
    )

    package_b20 = get_package("B", "2.0.0")
    package_b10 = get_package("B", "1.0.0")

    repo.add_package(package_a)
    repo.add_package(package_b10)
    repo.add_package(package_b20)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_b10},
            {"job": "install", "package": package_b20},
            {"job": "install", "package": package_a},
        ],
    )


def test_solver_synchronize_single(
    package: ProjectPackage, pool: RepositoryPool, io: NullIO
) -> None:
    package_a = get_package("a", "1.0")

    solver = Solver(package, pool, [package_a], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction, [{"job": "remove", "package": package_a}], synchronize=True
    )


def test_solver_cannot_choose_another_version_for_directory_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    demo = get_package("demo", "0.1.0")
    foo = get_package("foo", "1.2.3")
    foo.add_dependency(Factory.create_dependency("demo", "<0.1.2"))
    repo.add_package(foo)
    repo.add_package(demo)
    repo.add_package(pendulum)

    project_dir = shutil.copytree(
        fixture_dir("git") / "github.com" / "demo" / "demo", tmp_path / "project"
    )
    path = project_dir.as_posix()

    package.add_dependency(Factory.create_dependency("demo", {"path": path}))
    package.add_dependency(Factory.create_dependency("foo", "^1.2.3"))

    # This is not solvable since the demo version is pinned
    # via the directory dependency
    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_cannot_choose_another_version_for_file_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    demo = get_package("demo", "0.0.8")
    foo = get_package("foo", "1.2.3")
    foo.add_dependency(Factory.create_dependency("demo", "<0.1.0"))
    repo.add_package(foo)
    repo.add_package(demo)
    repo.add_package(pendulum)

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    path = shutil.copy(
        fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl", project_dir
    )

    package.add_dependency(Factory.create_dependency("demo", {"path": path}))
    package.add_dependency(Factory.create_dependency("foo", "^1.2.3"))

    # This is not solvable since the demo version is pinned
    # via the file dependency
    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_cannot_choose_another_version_for_git_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    pendulum = get_package("pendulum", "2.0.3")
    demo = get_package("demo", "0.0.8")
    foo = get_package("foo", "1.2.3")
    foo.add_dependency(Factory.create_dependency("demo", "<0.1.0"))
    repo.add_package(foo)
    repo.add_package(demo)
    repo.add_package(pendulum)

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )
    package.add_dependency(Factory.create_dependency("foo", "^1.2.3"))

    # This is not solvable since the demo version is pinned
    # via the file dependency
    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_cannot_choose_another_version_for_url_dependencies(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    http: responses.RequestsMock,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    path = shutil.copy(
        fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl", project_dir
    )

    http.get(
        "https://files.pythonhosted.org/demo-0.1.0-py2.py3-none-any.whl",
        body=Path(path).read_bytes(),
    )
    pendulum = get_package("pendulum", "2.0.3")
    demo = get_package("demo", "0.0.8")
    foo = get_package("foo", "1.2.3")
    foo.add_dependency(Factory.create_dependency("demo", "<0.1.0"))
    repo.add_package(foo)
    repo.add_package(demo)
    repo.add_package(pendulum)

    package.add_dependency(
        Factory.create_dependency(
            "demo",
            {
                "url": "https://files.pythonhosted.org/distributions/demo-0.1.0-py2.py3-none-any.whl"
            },
        )
    )
    package.add_dependency(Factory.create_dependency("foo", "^1.2.3"))

    # This is not solvable since the demo version is pinned
    # via the git dependency
    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_can_still_use_the_index_after_excluding_a_git_release(
    solver: Solver, repo: Repository, package: ProjectPackage, mocker: MockerFixture
) -> None:
    set_package_python_versions(solver.provider, ">=3.10,<3.13")
    package.add_dependency(get_dependency("f"))
    package.add_dependency(get_dependency("e"))
    f = get_package("f", "3")
    f.add_dependency(get_dependency("b"))
    e = get_package("e", "2")
    url = "https://example.org/b.git"
    e.add_dependency(
        get_dependency("b", {"git": url, "branch": "main", "python": ">=3.11"})
    )
    git = Package("b", "4", source_type="git", source_url=url, source_reference="main")
    git.python_versions = ">=3.11"
    mocker.patch.object(solver.provider, "_search_for_vcs", return_value=git)
    index = get_package("b", "3")
    for candidate in (f, e, index):
        repo.add_package(candidate)

    solved = solver.solve().get_solved_packages()

    assert solved[index].markers[MAIN_GROUP] == parse_marker("python_version == '3.10'")
    assert solved[git].markers[MAIN_GROUP] == parse_marker("python_version >= '3.11'")


def test_solver_uses_repository_where_url_dependency_does_not_support_python(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    pool: RepositoryPool,
    io: NullIO,
    mocker: MockerFixture,
) -> None:
    set_package_python_versions(solver.provider, ">=3.9")
    url = "https://example.org/a-2.0-py3-none-any.whl"
    package.add_dependency(get_dependency("a", {"url": url, "python": "<3.12"}))
    package.add_dependency(get_dependency("a", {"version": "*", "python": ">=3.12"}))
    direct = Package("a", "2.0", source_type="url", source_url=url)
    direct.python_versions = "<3.12"
    mocker.patch("poetry.puzzle.provider.Provider._search_for_url", return_value=direct)
    other = get_package("a", "1.0")
    repo.add_package(other)
    expected = {
        direct: parse_marker("python_version < '3.12'"),
        other: parse_marker("python_version >= '3.12'"),
    }

    solved = solver.solve().get_solved_packages()
    assert {p: info.markers[MAIN_GROUP] for p, info in solved.items()} == expected

    # The locked package from the URL must not be used for Python >= 3.12 either.
    relocked = Solver(package, pool, [], list(solved), io).solve().get_solved_packages()
    assert {p: info.markers[MAIN_GROUP] for p, info in relocked.items()} == expected


def test_solver_uses_repository_for_extras_where_url_dependency_does_not_support_python(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
) -> None:
    """
    "a[x]" is only required for Python versions that the URL package does not support.
    """
    set_package_python_versions(solver.provider, ">=3.9")
    url = "https://example.org/a-2.0-py3-none-any.whl"
    package.add_dependency(get_dependency("a", {"url": url, "python": "<3.12"}))
    package.add_dependency(get_dependency("b", {"version": "*", "python": ">=3.12"}))
    direct = Package("a", "2.0", source_type="url", source_url=url)
    direct.python_versions = "<3.12"
    direct.extras = {canonicalize_name("x"): []}
    mocker.patch("poetry.puzzle.provider.Provider._search_for_url", return_value=direct)
    other = get_package("a", "1.0")
    other.extras = {canonicalize_name("x"): []}
    b = get_package("b", "1.0")
    b.add_dependency(get_dependency("a", {"version": "*", "extras": ["x"]}))
    repo.add_package(other)
    repo.add_package(b)

    solved = solver.solve().get_solved_packages()

    assert {p: info.markers[MAIN_GROUP] for p, info in solved.items()} == {
        direct: parse_marker("python_version < '3.12'"),
        other: parse_marker("python_version >= '3.12'"),
        b: parse_marker("python_version >= '3.12'"),
    }


def test_solver_does_not_lock_url_dependency_with_extras_for_unsupported_python(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
) -> None:
    """
    "a[x]" is required for all Python versions, but the URL package does not support
    all of them. Failing is fine, using the URL package for all of them is not.
    """
    set_package_python_versions(solver.provider, ">=3.9")
    url = "https://example.org/a-2.0-py3-none-any.whl"
    package.add_dependency(get_dependency("a", {"url": url, "python": "<3.12"}))
    package.add_dependency(get_dependency("b", "*"))
    direct = Package("a", "2.0", source_type="url", source_url=url)
    direct.python_versions = "<3.12"
    direct.extras = {canonicalize_name("x"): []}
    mocker.patch("poetry.puzzle.provider.Provider._search_for_url", return_value=direct)
    other = get_package("a", "1.0")
    other.extras = {canonicalize_name("x"): []}
    b = get_package("b", "1.0")
    b.add_dependency(get_dependency("a", {"version": "*", "extras": ["x"]}))
    repo.add_package(other)
    repo.add_package(b)

    try:
        solved = solver.solve().get_solved_packages()
    except SolverProblemError:
        return

    assert {p: info.markers[MAIN_GROUP] for p, info in solved.items()} == {
        direct: parse_marker("python_version < '3.12'"),
        other: parse_marker("python_version >= '3.12'"),
        b: parse_marker(""),
    }


@pytest.mark.parametrize("requirements", [("b", "c"), ("c", "b")])
def test_solver_does_not_reuse_url_dependency_when_python_scope_widens_later(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    pool: RepositoryPool,
    io: NullIO,
    mocker: MockerFixture,
    requirements: tuple[str, str],
) -> None:
    """
    "b" only requires "a" for Python versions that the URL package supports,
    "c" requires it for all Python versions. The search result for the requirement
    of "b" must not be reused after "c" has been selected.
    """
    set_package_python_versions(solver.provider, ">=3.9")
    url = "https://example.org/a-2.0-py3-none-any.whl"
    package.add_dependency(get_dependency("a", {"url": url, "python": "<3.10"}))
    package.add_dependency(get_dependency("a", {"version": "*", "python": "~3.10"}))
    for name in requirements:
        package.add_dependency(get_dependency(name, "*"))
    direct = Package("a", "2.0", source_type="url", source_url=url)
    direct.python_versions = "<3.13"
    mocker.patch("poetry.puzzle.provider.Provider._search_for_url", return_value=direct)
    other = get_package("a", "1.0")
    b = get_package("b", "1.0")
    b.add_dependency(get_dependency("a", {"version": "*", "python": "<3.13"}))
    c = get_package("c", "1.0")
    c.add_dependency(get_dependency("a", "*"))
    for candidate in (other, b, c):
        repo.add_package(candidate)
    expected = {
        direct: parse_marker("python_version < '3.11'"),
        other: parse_marker("python_version > '3.10'"),
        b: parse_marker(""),
        c: parse_marker(""),
    }

    solved = solver.solve().get_solved_packages()
    assert {p: info.markers[MAIN_GROUP] for p, info in solved.items()} == expected

    # Locking again must not change the result.
    relocked = Solver(package, pool, [], list(solved), io).solve().get_solved_packages()
    assert {p: info.markers[MAIN_GROUP] for p, info in relocked.items()} == expected


@pytest.mark.parametrize("explicit_source", [True, False])
def test_solver_cannot_choose_url_dependency_for_explicit_source(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    explicit_source: bool,
) -> None:
    """A direct origin dependency cannot satisfy a version dependency with an explicit
    source. (It can satisfy a version dependency without an explicit source.)
    """
    package.add_dependency(
        Factory.create_dependency(
            "demo",
            {
                "markers": "sys_platform != 'darwin'",
                "url": "https://files.pythonhosted.org/distributions/demo-0.1.0-py2.py3-none-any.whl",
            },
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "demo",
            {
                "version": "0.1.0",
                "markers": "sys_platform == 'darwin'",
                "source": "repo" if explicit_source else None,
            },
        )
    )

    package_pendulum = get_package("pendulum", "1.4.4")
    package_demo = Package(
        "demo",
        "0.1.0",
        source_type="legacy" if explicit_source else None,
        source_reference="repo" if explicit_source else None,
    )
    package_demo_url = Package(
        "demo",
        "0.1.0",
        source_type="url",
        source_url="https://files.pythonhosted.org/distributions/demo-0.1.0-py2.py3-none-any.whl",
    )
    # The url demo dependency depends on pendulum.
    repo.add_package(package_pendulum)
    repo.add_package(package_demo)

    transaction = solver.solve()

    if explicit_source:
        # direct origin cannot satisfy explicit source
        # -> package_demo MUST be included
        expected = [
            {"job": "install", "package": package_pendulum},
            {"job": "install", "package": package_demo_url},
            {"job": "install", "package": package_demo},
        ]
    else:
        # direct origin can satisfy dependency without source
        # -> package_demo NEED NOT (but could) be included
        expected = [
            {"job": "install", "package": package_pendulum},
            {"job": "install", "package": package_demo_url},
        ]

    check_solver_result(transaction, expected)


def test_solver_should_not_update_same_version_packages_if_installed_has_no_source_type(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package.add_dependency(Factory.create_dependency("foo", "1.0.0"))

    foo = Package(
        "foo",
        "1.0.0",
        source_type="legacy",
        source_url="https://foo.bar",
        source_reference="custom",
    )
    repo.add_package(foo)

    solver = Solver(package, pool, [get_package("foo", "1.0.0")], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction, [{"job": "install", "package": foo, "skipped": True}]
    )


def test_solver_should_use_the_python_constraint_from_the_environment_if_available(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    set_package_python_versions(solver.provider, "~2.7 || ^3.5")
    package.add_dependency(Factory.create_dependency("A", "^1.0"))

    a = get_package("A", "1.0.0")
    a.add_dependency(
        Factory.create_dependency(
            "B", {"version": "^1.0.0", "markers": 'python_version < "3.2"'}
        )
    )
    b = get_package("B", "1.0.0")
    b.python_versions = ">=2.6, <3"

    repo.add_package(a)
    repo.add_package(b)

    with solver.use_environment(MockEnv((2, 7, 18))):
        transaction = solver.solve()

    check_solver_result(
        transaction,
        [{"job": "install", "package": b}, {"job": "install", "package": a}],
    )


def test_solver_should_resolve_all_versions_for_multiple_duplicate_dependencies(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.python_versions = "~2.7 || ^3.5"
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "^1.0", "markers": "python_version < '3.5'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "^2.0", "markers": "python_version >= '3.5'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "B", {"version": "^3.0", "markers": "python_version < '3.5'"}
        )
    )
    package.add_dependency(
        Factory.create_dependency(
            "B", {"version": "^4.0", "markers": "python_version >= '3.5'"}
        )
    )

    package_a10 = get_package("A", "1.0.0")
    package_a20 = get_package("A", "2.0.0")
    package_b30 = get_package("B", "3.0.0")
    package_b40 = get_package("B", "4.0.0")

    repo.add_package(package_a10)
    repo.add_package(package_a20)
    repo.add_package(package_b30)
    repo.add_package(package_b40)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_a10},
            {"job": "install", "package": package_a20},
            {"job": "install", "package": package_b30},
            {"job": "install", "package": package_b40},
        ],
    )


def test_solver_should_not_raise_errors_for_irrelevant_python_constraints(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.python_versions = "^3.6"
    set_package_python_versions(solver.provider, "^3.6")
    package.add_dependency(
        Factory.create_dependency("dataclasses", {"version": "^0.7", "python": "<3.7"})
    )

    dataclasses = get_package("dataclasses", "0.7")
    dataclasses.python_versions = ">=3.6, <3.7"

    repo.add_package(dataclasses)
    transaction = solver.solve()

    check_solver_result(transaction, [{"job": "install", "package": dataclasses}])


def test_solver_can_resolve_transitive_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(Factory.create_dependency("requests", "^2.24.0"))
    package.add_dependency(Factory.create_dependency("PyOTA", "^2.1.0"))

    requests = get_package("requests", "2.24.0")
    requests.add_dependency(Factory.create_dependency("certifi", ">=2017.4.17"))
    dep = get_dependency("PyOpenSSL", ">=0.14")
    requests.add_dependency(
        Factory.create_dependency("PyOpenSSL", {"version": ">=0.14", "optional": True})
    )
    requests.extras = {canonicalize_name("security"): [dep]}
    pyota = get_package("PyOTA", "2.1.0")
    pyota.add_dependency(
        Factory.create_dependency(
            "requests", {"version": ">=2.24.0", "extras": ["security"]}
        )
    )

    repo.add_package(requests)
    repo.add_package(pyota)
    repo.add_package(get_package("certifi", "2017.4.17"))
    repo.add_package(get_package("pyopenssl", "0.14"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": get_package("certifi", "2017.4.17")},
            {"job": "install", "package": get_package("pyopenssl", "0.14")},
            {"job": "install", "package": requests},
            {"job": "install", "package": pyota},
        ],
    )


def test_solver_can_resolve_for_packages_with_missing_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    package.add_dependency(
        Factory.create_dependency(
            "django-anymail", {"version": "^6.0", "extras": ["postmark"]}
        )
    )

    django_anymail = get_package("django-anymail", "6.1.0")
    django_anymail.add_dependency(Factory.create_dependency("django", ">=2.0"))
    django_anymail.add_dependency(Factory.create_dependency("requests", ">=2.4.3"))
    django_anymail.add_dependency(
        Factory.create_dependency("boto3", {"version": "*", "optional": True})
    )
    django_anymail.extras = {
        canonicalize_name("amazon_ses"): [Factory.create_dependency("boto3", "*")]
    }
    django = get_package("django", "2.2.0")
    boto3 = get_package("boto3", "1.0.0")
    requests = get_package("requests", "2.24.0")

    repo.add_package(django_anymail)
    repo.add_package(django)
    repo.add_package(boto3)
    repo.add_package(requests)

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": django},
            {"job": "install", "package": requests},
            {"job": "install", "package": django_anymail},
        ],
    )


def test_solver_can_resolve_python_restricted_package_dependencies(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    package.add_dependency(
        Factory.create_dependency("futures", {"version": "^3.3.0", "python": "~2.7"})
    )
    package.add_dependency(
        Factory.create_dependency("pre-commit", {"version": "^2.6", "python": "^3.6.1"})
    )

    futures = Package("futures", "3.3.0")
    futures.python_versions = ">=2.6, <3"

    pre_commit = Package("pre-commit", "2.7.1")
    pre_commit.python_versions = ">=3.6.1"

    repo.add_package(futures)
    repo.add_package(pre_commit)

    solver = Solver(package, pool, [], [futures, pre_commit], io)
    transaction = solver.solve(use_latest=[canonicalize_name("pre-commit")])

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": futures},
            {"job": "install", "package": pre_commit},
        ],
    )


@pytest.mark.parametrize("virtualenv_before_pre_commit", [False, True])
def test_solver_should_not_raise_errors_for_irrelevant_transitive_python_constraints(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
    virtualenv_before_pre_commit: bool,
) -> None:
    package.python_versions = "~2.7 || ^3.5"
    set_package_python_versions(solver.provider, "~2.7 || ^3.5")
    package.add_dependency(Factory.create_dependency("virtualenv", "^20.4.3"))
    package.add_dependency(
        Factory.create_dependency("pre-commit", {"version": "^2.6", "python": "^3.6.1"})
    )

    virtualenv = get_package("virtualenv", "20.4.3")
    virtualenv.python_versions = "!=3.0.*,!=3.1.*,!=3.2.*,!=3.3.*,>=2.7"
    virtualenv.add_dependency(
        Factory.create_dependency(
            "importlib-resources", {"version": "*", "markers": 'python_version < "3.7"'}
        )
    )

    pre_commit = Package("pre-commit", "2.7.1")
    pre_commit.python_versions = ">=3.6.1"
    pre_commit.add_dependency(
        Factory.create_dependency(
            "importlib-resources", {"version": "*", "markers": 'python_version < "3.7"'}
        )
    )

    importlib_resources = get_package("importlib-resources", "5.1.2")
    importlib_resources.python_versions = ">=3.6"

    importlib_resources_3_2_1 = get_package("importlib-resources", "3.2.1")
    importlib_resources_3_2_1.python_versions = (
        "!=3.0.*,!=3.1.*,!=3.2.*,!=3.3.*,!=3.4.*,>=2.7"
    )

    repo.add_package(virtualenv)
    repo.add_package(pre_commit)
    repo.add_package(importlib_resources)
    repo.add_package(importlib_resources_3_2_1)

    def patched_choose_next(unsatisfied: list[Dependency]) -> Dependency:
        order = (
            ("root", "virtualenv", "pre-commit", "importlib-resources")
            if virtualenv_before_pre_commit
            else ("root", "pre-commit", "virtualenv", "importlib-resources")
        )
        for preferred in order:
            for dep in unsatisfied:
                if dep.name == preferred:
                    return dep
        raise RuntimeError

    mocker.patch(
        "poetry.puzzle.resolution_model.ResolutionModel.choose_next",
        side_effect=patched_choose_next,
    )

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": importlib_resources_3_2_1},
            {"job": "install", "package": pre_commit},
            {"job": "install", "package": virtualenv},
        ],
    )


@pytest.mark.parametrize("numpy_before_pandas", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
def test_solver_should_not_raise_errors_for_irrelevant_transitive_python_constraints2(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    mocker: MockerFixture,
    numpy_before_pandas: bool,
    conflict: bool,
) -> None:
    """This time with overrides."""
    package.python_versions = ">=3.6.2, <3.10"
    set_package_python_versions(solver.provider, ">=3.6.2, <3.10")
    package.add_dependency(Factory.create_dependency("pandas", ">=1"))
    package.add_dependency(
        Factory.create_dependency("numpy", {"version": ">=1.20.0", "python": ">=3.7"})
    )
    package.add_dependency(
        Factory.create_dependency("numpy", {"version": "*", "python": "<3.7"})
    )

    pandas = get_package("pandas", "1.1.5")
    pandas.add_dependency(Factory.create_dependency("numpy", ">=1.15"))

    numpy_19 = get_package("numpy", "1.19")
    numpy_19.python_versions = ">=3.6"
    numpy_20 = get_package("numpy", "1.20")
    numpy_20.python_versions = ">=3.8" if conflict else ">=3.7"

    repo.add_package(pandas)
    repo.add_package(numpy_19)
    repo.add_package(numpy_20)

    def patched_choose_next(unsatisfied: list[Dependency]) -> Dependency:
        order = (
            ("root", "pandas", "numpy")
            if numpy_before_pandas
            else ("root", "numpy", "pandas")
        )
        for preferred in order:
            for dep in unsatisfied:
                if dep.name == preferred:
                    return dep
        raise RuntimeError

    mocker.patch(
        "poetry.puzzle.resolution_model.ResolutionModel.choose_next",
        side_effect=patched_choose_next,
    )

    if conflict:
        with pytest.raises(SolverProblemError):
            solver.solve()
    else:
        transaction = solver.solve()

        check_solver_result(
            transaction,
            [
                {"job": "install", "package": numpy_19},
                {"job": "install", "package": numpy_20},
                {"job": "install", "package": pandas},
            ],
        )


@pytest.mark.parametrize("is_locked", [False, True])
def test_solver_keeps_multiple_locked_dependencies_for_same_package(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    is_locked: bool,
) -> None:
    package.add_dependency(
        Factory.create_dependency("A", {"version": "~1.1", "python": "<3.7"})
    )
    package.add_dependency(
        Factory.create_dependency("A", {"version": "~1.2", "python": ">=3.7"})
    )

    a11 = Package("A", "1.1")
    a12 = Package("A", "1.2")

    a11.add_dependency(Factory.create_dependency("B", {"version": ">=0.3"}))
    a12.add_dependency(Factory.create_dependency("B", {"version": ">=0.3"}))

    b03 = Package("B", "0.3")
    b04 = Package("B", "0.4")
    b04.python_versions = ">=3.6.2,<4.0.0"

    repo.add_package(a11)
    repo.add_package(a12)
    repo.add_package(b03)
    repo.add_package(b04)

    if is_locked:
        a11_locked = a11.clone()
        a11_locked.python_versions = "<3.7"
        a12_locked = a12.clone()
        a12_locked.python_versions = ">=3.7"
        locked = [a11_locked, a12_locked, b03.clone(), b04.clone()]
    else:
        locked = []

    solver = Solver(package, pool, [], locked, io)
    set_package_python_versions(solver.provider, "^3.6")
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": b03},
            {"job": "install", "package": b04},
            {"job": "install", "package": a11},
            {"job": "install", "package": a12},
        ],
    )


@pytest.mark.parametrize("is_locked", [False, True])
def test_solver_does_not_update_ref_of_locked_vcs_package(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    is_locked: bool,
) -> None:
    locked_ref = "123456"
    latest_ref = "9cf87a285a2d3fbb0b9fa621997b3acc3631ed24"
    demo_locked = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=locked_ref,
    )
    demo_locked.add_dependency(Factory.create_dependency("pendulum", "*"))
    demo_latest = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=latest_ref,
    )
    locked = [demo_locked] if is_locked else []

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )

    # transitive dependencies of demo
    pendulum = get_package("pendulum", "2.0.3")
    repo.add_package(pendulum)

    solver = Solver(package, pool, [], locked, io)
    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo_locked if is_locked else demo_latest},
        ],
    )

    op = ops[1]

    assert op.package.source_type == "git"
    assert op.package.source_reference == DEFAULT_SOURCE_REF
    assert op.package.source_resolved_reference == (
        locked_ref if is_locked else latest_ref
    )


def test_solver_does_not_fetch_locked_vcs_package_with_ref(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    mocker: MockerFixture,
) -> None:
    locked_ref = "123456"
    demo_locked = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=locked_ref,
    )
    demo_locked.add_dependency(Factory.create_dependency("pendulum", "*"))

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )

    # transitive dependencies of demo
    pendulum = get_package("pendulum", "2.0.3")
    repo.add_package(pendulum)

    solver = Solver(package, pool, [], [demo_locked], io)
    spy = mocker.spy(solver._provider, "_search_for_vcs")

    solver.solve()

    spy.assert_not_called()


@pytest.mark.parametrize("required_version", ["0.1.2", "0.1.3"])
def test_solver_updates_locked_vcs_package_if_locked_version_is_not_sufficient(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    required_version: str,
) -> None:
    """
    The locked version of a direct origin dependency must not be enforced
    if another package requires the version that is available in the meantime.
    """
    demo_locked = Package(
        "demo",
        "0.1.1",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference="123456",
    )
    demo_latest = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=MOCK_DEFAULT_GIT_REVISION,
    )

    package.add_dependency(
        Factory.create_dependency("demo", {"git": "https://github.com/demo/demo.git"})
    )
    package.add_dependency(Factory.create_dependency("other", "*"))

    other = get_package("other", "1.0")
    other.add_dependency(Factory.create_dependency("demo", f">={required_version}"))
    pendulum = get_package("pendulum", "2.0.3")  # required by demo
    repo.add_package(other)
    repo.add_package(pendulum)

    solver = Solver(package, pool, [], [demo_locked], io)
    if required_version == "0.1.3":
        with pytest.raises(SolverProblemError, match=r"demo \(>=0\.1\.3\)"):
            solver.solve()
        return

    transaction = solver.solve()

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo_latest},
            {"job": "install", "package": other},
        ],
    )
    assert ops[1].package.source_resolved_reference == MOCK_DEFAULT_GIT_REVISION


@pytest.mark.parametrize("extras_required_by_root", [False, True])
def test_solver_locked_vcs_package_required_with_and_without_extras(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    mocker: MockerFixture,
    extras_required_by_root: bool,
) -> None:
    """
    If the reference has moved since the last lock, the requirements with and
    without extras must not be pinned to different revisions.
    """
    locked_revision = "123456"
    demo_locked = Package(
        "demo",
        "0.1.2",
        source_type="git",
        source_url="https://github.com/demo/demo.git",
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference=locked_revision,
    )
    demo_locked.extras = {
        canonicalize_name("foo"): [get_dependency("cleo", optional=True)]
    }
    demo_locked.add_dependency(Factory.create_dependency("pendulum", "*"))

    demo_dependency = Factory.create_dependency(
        "demo", {"git": "https://github.com/demo/demo.git"}
    )
    demo_foo_dependency = Factory.create_dependency(
        "demo", {"git": "https://github.com/demo/demo.git", "extras": ["foo"]}
    )

    package.add_dependency(demo_dependency)
    package.add_dependency(Factory.create_dependency("other", "*"))
    other = get_package("other", "1.0")
    (package if extras_required_by_root else other).add_dependency(demo_foo_dependency)

    repo.add_package(other)
    repo.add_package(get_package("pendulum", "2.0.3"))  # required by demo
    repo.add_package(get_package("cleo", "1.0.0"))  # required by demo[foo]

    solver = Solver(package, pool, [], [demo_locked], io)
    fetch = mocker.spy(solver.provider, "_search_for_vcs")
    ops = solver.solve().calculate_operations()

    assert sorted(op.package.name for op in ops) == [
        "cleo",
        "demo",
        "other",
        "pendulum",
    ]
    demo = next(op.package for op in ops if op.package.name == "demo")
    assert demo.source_resolved_reference == locked_revision
    fetch.assert_not_called()


def test_solver_adds_requirements_of_new_extra_of_locked_vcs_package(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """
    The locked package only contains the requirements of the extras that were active
    when locking. If one of them is shared with an extra that is requested later,
    the other requirements of the new extra must not be left out.
    """
    url = "https://github.com/demo/demo.git"
    revision = "1" * 40

    def get_package_from_vcs(*_: Any, **__: Any) -> Package:
        demo = PackageInfo(
            name="demo",
            version="1.0",
            requires_dist=[
                'shared ; extra == "foo" or extra == "bar"',
                'only-bar ; extra == "bar"',
            ],
        ).to_package()
        demo._source_type = "git"
        demo._source_url = url
        demo._source_reference = DEFAULT_SOURCE_REF
        demo._source_resolved_reference = revision
        return demo

    mocker.patch(
        "poetry.packages.direct_origin.DirectOrigin.get_package_from_vcs",
        side_effect=get_package_from_vcs,
    )
    repo.add_package(get_package("shared", "1.0"))
    repo.add_package(get_package("only-bar", "1.0"))

    old_package = package.clone()
    old_package.add_dependency(
        Factory.create_dependency("demo", {"git": url, "extras": ["foo"]})
    )
    locker = Locker(tmp_path / "poetry.lock", {})
    solved = Solver(old_package, pool, [], [], io).solve().get_solved_packages()
    assert {p.name for p in solved} == {"demo", "shared"}
    locker.set_lock_data(old_package, solved)

    # The branch has moved since the last lock.
    revision = "2" * 40
    package.add_dependency(
        Factory.create_dependency("demo", {"git": url, "extras": ["foo", "bar"]})
    )
    locked = locker.locked_repository().packages
    solved = Solver(package, pool, [], locked, io).solve().get_solved_packages()

    assert {p.name for p in solved} == {"demo", "shared", "only-bar"}
    demo = next(p for p in solved if p.name == "demo")
    assert demo.source_resolved_reference == "1" * 40

    # Removing bar again must also remove its optional requirement.
    locker.set_lock_data(package, solved)
    locked = locker.locked_repository().packages
    solved = Solver(old_package, pool, [], locked, io).solve().get_solved_packages()
    assert {p.name for p in solved} == {"demo", "shared"}


@pytest.mark.parametrize(
    "references",
    [
        {"branch": "main", "tag": "v0.1.2"},
        {"branch": "main", "rev": "9cf87a2"},
        {"tag": "v0.1.2", "rev": "9cf87a2"},
    ],
    ids=lambda references: "-".join(references),
)
def test_solver_does_not_drop_vcs_dependency_with_multiple_references(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    pool: RepositoryPool,
    io: NullIO,
    references: dict[str, str],
) -> None:
    package.add_dependency(
        Factory.create_dependency(
            "demo", {"git": "https://github.com/demo/demo.git", **references}
        )
    )
    repo.add_package(get_package("pendulum", "2.0.3"))  # required by demo

    ops = solver.solve().calculate_operations()

    assert [op.package.name for op in ops] == ["pendulum", "demo"]
    assert ops[1].package.source_reference == (
        references.get("rev") or references["tag"]
    )
    assert ops[1].package.source_resolved_reference == MOCK_DEFAULT_GIT_REVISION

    # The locked package must also be found when installing from the lock file.
    locked = [op.package for op in ops]
    installer = Solver(package, pool, [], locked, io)
    installer.provider.load_deferred(False)
    with installer.use_environment(MockEnv()):
        assert set(installer.solve().get_solved_packages()) == set(locked)


@pytest.mark.parametrize("root_requires_demo", [False, True])
def test_solver_falls_back_to_index_if_version_of_direct_origin_does_not_match(
    solver: Solver, repo: Repository, package: ProjectPackage, root_requires_demo: bool
) -> None:
    """
    If a direct origin does not provide a matching version,
    this must not rule out matching versions from the index.
    """
    # The version of the package in the git repository is 0.1.2.
    other_git = get_package("other", "2.0")
    other_git.add_dependency(
        Factory.create_dependency(
            "demo", {"git": "https://github.com/demo/demo.git"}
        ).with_constraint(">=3")
    )
    other_index = get_package("other", "1.0")
    other_index.add_dependency(get_dependency("demo", ">=3"))
    demo = get_package("demo", "3.0")
    repo.add_package(other_git)
    repo.add_package(other_index)
    repo.add_package(demo)
    repo.add_package(get_package("pendulum", "2.0.3"))  # required by demo from git

    package.add_dependency(get_dependency("other"))
    if root_requires_demo:
        # An already selected index package must not satisfy the git requirement.
        package.add_dependency(get_dependency("demo", ">=3"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": demo},
            {"job": "install", "package": other_index},
        ],
    )


def test_solver_uses_locked_revision_after_rejecting_branch_tip(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    url = "https://github.com/demo/demo.git"
    locked = Package(
        "demo",
        "3.0",
        source_type="git",
        source_url=url,
        source_reference=DEFAULT_SOURCE_REF,
        source_resolved_reference="1" * 40,
    )
    # Trying other 2.0 fetches the branch tip (0.1.2). Neither it nor the
    # locked revision satisfies >=4, but the lock still works for other 1.0.
    demo = Factory.create_dependency("demo", {"git": url})
    for version, constraint in [("2.0", ">=4"), ("1.0", ">=3")]:
        other = get_package("other", version)
        other.add_dependency(demo.with_constraint(constraint))
        repo.add_package(other)
    package.add_dependency(get_dependency("other"))

    solved = Solver(package, pool, [], [locked], io).solve().get_solved_packages()
    assert {p.name: p.version.text for p in solved} == {"other": "1.0", "demo": "3.0"}


def test_solver_direct_origin_dependency_with_extras_requested_by_other_package(
    solver: Solver,
    repo: Repository,
    package: ProjectPackage,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
) -> None:
    """
    Another package requires the same dependency with extras that is required
    by the project as direct origin dependency without any extras.
    """
    pendulum = get_package("pendulum", "2.0.3")  # required by demo
    cleo = get_package("cleo", "1.0.0")  # required by demo[foo]
    demo_foo = get_package("demo-foo", "1.2.3")
    demo_foo.add_dependency(
        Factory.create_dependency("demo", {"version": ">=0.1", "extras": ["foo"]})
    )
    repo.add_package(demo_foo)
    repo.add_package(pendulum)
    repo.add_package(cleo)

    project_dir = shutil.copytree(
        fixture_dir("git") / "github.com" / "demo" / "demo",
        tmp_path / "project",
    )
    path = project_dir.as_posix()

    # project requires path dependency of demo while demo-foo requires demo[foo]
    package.add_dependency(Factory.create_dependency("demo", {"path": path}))
    package.add_dependency(Factory.create_dependency("demo-foo", "^1.2.3"))

    transaction = solver.solve()

    demo = Package("demo", "0.1.2", source_type="directory", source_url=path)

    ops = check_solver_result(
        transaction,
        [
            {"job": "install", "package": cleo},
            {"job": "install", "package": pendulum},
            {"job": "install", "package": demo},
            {"job": "install", "package": demo_foo},
        ],
    )

    op = ops[2]

    assert op.package.name == "demo"
    assert op.package.version.text == "0.1.2"
    assert op.package.source_type == "directory"
    assert op.package.source_url == path


def test_solver_incompatible_dependency_with_and_without_extras(
    solver: Solver, repo: Repository, package: ProjectPackage
) -> None:
    """
    The solver first encounters a requirement for google-auth and then later an
    incompatible requirement for google-auth[aiohttp].

    Testcase derived from https://github.com/python-poetry/poetry/issues/6054.
    """
    # Incompatible requirements from foo and bar2.
    foo = get_package("foo", "1.0.0")
    foo.add_dependency(Factory.create_dependency("google-auth", {"version": "^1"}))

    bar = get_package("bar", "1.0.0")

    bar2 = get_package("bar", "2.0.0")
    bar2.add_dependency(
        Factory.create_dependency(
            "google-auth", {"version": "^2", "extras": ["aiohttp"]}
        )
    )

    baz = get_package("baz", "1.0.0")  # required by google-auth[aiohttp]

    google_auth = get_package("google-auth", "1.2.3")
    google_auth.extras = {canonicalize_name("aiohttp"): [get_dependency("baz", "^1.0")]}

    google_auth2 = get_package("google-auth", "2.3.4")
    google_auth2.extras = {
        canonicalize_name("aiohttp"): [get_dependency("baz", "^1.0")]
    }

    repo.add_package(foo)
    repo.add_package(bar)
    repo.add_package(bar2)
    repo.add_package(baz)
    repo.add_package(google_auth)
    repo.add_package(google_auth2)

    package.add_dependency(Factory.create_dependency("foo", ">=1"))
    package.add_dependency(Factory.create_dependency("bar", ">=1"))

    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": google_auth},
            {"job": "install", "package": bar},
            {"job": "install", "package": foo},
        ],
    )


def test_update_with_prerelease_and_no_solution(
    package: ProjectPackage, repo: Repository, pool: RepositoryPool, io: NullIO
) -> None:
    # Locked and installed: cleo which depends on an old version of crashtest.
    cleo = get_package("cleo", "1.0.0a5")
    crashtest = get_package("crashtest", "0.3.0")
    cleo.add_dependency(Factory.create_dependency("crashtest", {"version": "<0.4.0"}))
    installed = [cleo, crashtest]
    locked = [cleo, crashtest]

    # Try to upgrade to a new version of crashtest, this will be disallowed by the
    # dependency from cleo.
    package.add_dependency(Factory.create_dependency("cleo", "^1.0.0a5"))
    package.add_dependency(Factory.create_dependency("crashtest", "^0.4.0"))

    newer_crashtest = get_package("crashtest", "0.4.0")
    even_newer_crashtest = get_package("crashtest", "0.4.1")
    repo.add_package(cleo)
    repo.add_package(crashtest)
    repo.add_package(newer_crashtest)
    repo.add_package(even_newer_crashtest)

    solver = Solver(package, pool, installed, locked, io)

    with pytest.raises(SolverProblemError):
        solver.solve()


def test_solver_yanked_warning(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
) -> None:
    package.add_dependency(Factory.create_dependency("foo", "==1"))
    package.add_dependency(Factory.create_dependency("bar", "==2"))
    package.add_dependency(Factory.create_dependency("baz", "==3"))
    foo = get_package("foo", "1", yanked=False)
    bar = get_package("bar", "2", yanked=True)
    baz = get_package("baz", "3", yanked="just wrong")
    repo.add_package(foo)
    repo.add_package(bar)
    repo.add_package(baz)

    io = BufferedIO(decorated=False)
    solver = Solver(package, pool, [], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": bar},
            {"job": "install", "package": baz},
            {"job": "install", "package": foo},
        ],
    )
    error = io.fetch_error()
    assert "foo" not in error
    assert "The locked version 2 for bar is a yanked version." in error
    assert (
        "The locked version 3 for baz is a yanked version. Reason for being yanked:"
        " just wrong" in error
    )
    assert error.count("is a yanked version") == 2
    assert error.count("Reason for being yanked") == 1


@pytest.mark.parametrize("is_locked", [False, True])
def test_update_with_use_latest_vs_lock(
    package: ProjectPackage,
    repo: Repository,
    pool: RepositoryPool,
    io: NullIO,
    is_locked: bool,
) -> None:
    """
    A1 depends on B2, A2 and A3 depend on B1. Same for C.
    B1 depends on A2/C2, B2 depends on A1/C1.

    Because there are more versions of B than of A and C, B is resolved first
    so that latest version of B is used.
    There shouldn't be a difference between `poetry lock` (not is_locked)
    and `poetry update` (is_locked + use_latest)
    """
    # B added between A and C (and also alphabetically between)
    # to ensure that neither the first nor the last one is resolved first
    package.add_dependency(Factory.create_dependency("A", "*"))
    package.add_dependency(Factory.create_dependency("B", "*"))
    package.add_dependency(Factory.create_dependency("C", "*"))

    package_a1 = get_package("A", "1")
    package_a1.add_dependency(Factory.create_dependency("B", "3"))
    package_a2 = get_package("A", "2")
    package_a2.add_dependency(Factory.create_dependency("B", "1"))

    package_c1 = get_package("C", "1")
    package_c1.add_dependency(Factory.create_dependency("B", "3"))
    package_c2 = get_package("C", "2")
    package_c2.add_dependency(Factory.create_dependency("B", "1"))

    package_b1 = get_package("B", "1")
    package_b1.add_dependency(Factory.create_dependency("A", "2"))
    package_b1.add_dependency(Factory.create_dependency("C", "2"))
    package_b2 = get_package("B", "2")
    package_b2.add_dependency(Factory.create_dependency("A", "1"))
    package_b2.add_dependency(Factory.create_dependency("C", "1"))
    package_b3 = get_package("B", "3")
    package_b3.add_dependency(Factory.create_dependency("A", "1"))
    package_b3.add_dependency(Factory.create_dependency("C", "1"))

    repo.add_package(package_a1)
    repo.add_package(package_a2)
    repo.add_package(package_b1)
    repo.add_package(package_b2)
    repo.add_package(package_b3)
    repo.add_package(package_c1)
    repo.add_package(package_c2)

    if is_locked:
        locked = [package_a1, package_b3, package_c1]
        use_latest = [package.name for package in locked]
    else:
        locked = []
        use_latest = []

    solver = Solver(package, pool, [], locked, io)
    transaction = solver.solve(use_latest)

    check_solver_result(
        transaction,
        [
            {"job": "install", "package": package_c1},
            {"job": "install", "package": package_b3},
            {"job": "install", "package": package_a1},
        ],
    )


@pytest.mark.parametrize("with_extra", [False, True])
def test_solver_resolves_duplicate_dependency_in_extra(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
    with_extra: bool,
) -> None:
    """
    Without extras, a newer version of B can be chosen than with extras.
    See https://github.com/python-poetry/poetry/issues/8380.
    """
    constraint: dict[str, Any] = {"version": "*"}
    if with_extra:
        constraint["extras"] = ["foo"]
    package.add_dependency(Factory.create_dependency("A", constraint))

    package_a = get_package("A", "1.0")
    package_b1 = get_package("B", "1.0")
    package_b2 = get_package("B", "2.0")

    dep = get_dependency("B", ">=1.0")
    package_a.add_dependency(dep)

    dep_extra = get_dependency("B", "^1.0", optional=True)
    dep_extra.marker = parse_marker("extra == 'foo'")
    package_a.extras = {canonicalize_name("foo"): [dep_extra]}
    package_a.add_dependency(dep_extra)

    repo.add_package(package_a)
    repo.add_package(package_b1)
    repo.add_package(package_b2)

    solver = Solver(package, pool, [], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        (
            [
                {"job": "install", "package": package_b1 if with_extra else package_b2},
                {"job": "install", "package": package_a},
            ]
        ),
    )


def test_solver_resolves_conflicting_dependency_in_root_extra(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
) -> None:
    package_a1 = get_package("A", "1.0")
    package_a2 = get_package("A", "2.0")

    dep = get_dependency("A", {"version": "1.0", "markers": "extra != 'foo'"})
    package.add_dependency(dep)

    dep_extra = get_dependency("A", "2.0", optional=True)
    dep_extra._in_extras = [canonicalize_name("foo")]
    package.extras = {canonicalize_name("foo"): [dep_extra]}
    package.add_dependency(dep_extra)

    repo.add_package(package_a1)
    repo.add_package(package_a2)

    solver = Solver(package, pool, [], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        (
            [
                {"job": "install", "package": package_a1},
                {"job": "install", "package": package_a2},
            ]
        ),
    )
    solved_packages = transaction.get_solved_packages()
    assert solved_packages[package_a1].markers[MAIN_GROUP] == parse_marker(
        "extra != 'foo'"
    )
    assert solved_packages[package_a2].markers[MAIN_GROUP] == parse_marker(
        "extra == 'foo'"
    )


@pytest.mark.parametrize("with_shared_dependency", [False, True])
def test_solver_locks_versions_selected_by_a_root_extra(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
    with_shared_dependency: bool,
) -> None:
    package_a1 = get_package("A", "1.0")
    package_a2 = get_package("A", "2.0")
    foo = canonicalize_name("foo")
    dep_extra = get_dependency("A", "1.0", optional=True)
    dep_extra._in_extras = [foo]
    package.extras = {foo: [dep_extra]}
    package.add_dependency(get_dependency("A", ">=1.0"))
    package.add_dependency(dep_extra)
    repo.add_package(package_a1)
    repo.add_package(package_a2)

    package_b = get_package("B", "1.0")
    package_c1 = get_package("C", "1.0")
    package_c2 = get_package("C", "2.0")
    if with_shared_dependency:
        # B remains required in both branches, but which C satisfies it depends on A.
        package.add_dependency(get_dependency("B", "*"))
        package_a1.add_dependency(get_dependency("C", "1.0"))
        package_b.add_dependency(get_dependency("C", ">=1.0"))
        for candidate in (package_b, package_c1, package_c2):
            repo.add_package(candidate)

    solved = Solver(package, pool, [], [], io).solve().get_solved_packages()
    assert solved[package_a1].markers[MAIN_GROUP] == parse_marker("extra == 'foo'")
    assert solved[package_a2].markers[MAIN_GROUP] == parse_marker("extra != 'foo'")
    if with_shared_dependency:
        assert solved[package_b].markers[MAIN_GROUP].is_any()
        assert solved[package_c1].markers[MAIN_GROUP] == parse_marker("extra == 'foo'")
        assert solved[package_c2].markers[MAIN_GROUP] == parse_marker("extra != 'foo'")


def test_solver_covers_unmatched_root_markers_with_different_child_extras(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
) -> None:
    package_a = get_package("A", "1.0")
    package_a.extras = {canonicalize_name(extra): [] for extra in ("win", "linux")}
    package_b = get_package("B", "1.0")
    repo.add_package(package_a)
    repo.add_package(package_b)

    foo = canonicalize_name("foo")
    root_extra = []
    for extra, platform in (("win", "win32"), ("linux", "linux")):
        dep = get_dependency(
            "A",
            {"extras": [extra], "markers": f"sys_platform == '{platform}'"},
            optional=True,
        )
        dep._in_extras = [foo]
        root_extra.append(dep)
        package.add_dependency(dep)
    package.extras = {foo: root_extra}
    package.add_dependency(get_dependency("B", "*"))

    solved = Solver(package, pool, [], [], io).solve().get_solved_packages()
    assert solved[package_b].markers[MAIN_GROUP].is_any()
    marker = solved[package_a].markers[MAIN_GROUP]
    assert marker.validate({"extra": {foo}, "sys_platform": "linux"})
    assert marker.validate({"extra": {foo}, "sys_platform": "win32"})
    assert not marker.validate({"extra": set(), "sys_platform": "linux"})
    assert not marker.validate({"extra": {foo}, "sys_platform": "darwin"})


def test_solver_resolves_conflicting_dependency_in_root_extras(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
) -> None:
    package_a1 = get_package("A", "1.0")
    package_a2 = get_package("A", "2.0")

    dep_extra1 = get_dependency(  # extra == 'foo' is implicit via _in_extras!
        "A", {"version": "1.0", "markers": "extra != 'bar'"}, optional=True
    )
    dep_extra1._in_extras = [canonicalize_name("foo")]
    package.add_dependency(dep_extra1)

    dep_extra2 = get_dependency(  # extra == 'bar' is implicit via _in_extras!
        "A", {"version": "2.0", "markers": "extra != 'foo'"}, optional=True
    )
    dep_extra2._in_extras = [canonicalize_name("bar")]
    package.extras = {
        canonicalize_name("foo"): [dep_extra1],
        canonicalize_name("bar"): [dep_extra2],
    }
    package.add_dependency(dep_extra1)
    package.add_dependency(dep_extra2)

    repo.add_package(package_a1)
    repo.add_package(package_a2)

    solver = Solver(package, pool, [], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        (
            [
                {"job": "install", "package": package_a1},
                {"job": "install", "package": package_a2},
            ]
        ),
    )
    solved_packages = transaction.get_solved_packages()
    assert solved_packages[package_a1].markers[MAIN_GROUP] == parse_marker(
        "extra == 'foo' and extra != 'bar'"
    )
    assert solved_packages[package_a2].markers[MAIN_GROUP] == parse_marker(
        "extra == 'bar' and extra != 'foo'"
    )


@pytest.mark.parametrize("with_extra", [False, True])
def test_solver_resolves_duplicate_dependency_in_root_extra_for_installation(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
    with_extra: bool,
) -> None:
    """
    Without extras, a newer version of A can be chosen than with root extras.
    """
    extra = [canonicalize_name("foo")] if with_extra else []

    package_a1 = get_package("A", "1.0")
    package_a2 = get_package("A", "2.0")

    dep = get_dependency("A", ">=1.0")
    package.add_dependency(dep)

    dep_extra = get_dependency("A", "^1.0", optional=True)
    dep_extra.marker = parse_marker("extra == 'foo'")
    package.extras = {canonicalize_name("foo"): [dep_extra]}
    package.add_dependency(dep_extra)

    repo.add_package(package_a1)
    repo.add_package(package_a2)

    solver = Solver(
        package, pool, [], [package_a1, package_a2], io, active_root_extras=extra
    )
    with solver.use_environment(MockEnv()):
        transaction = solver.solve()

    check_solver_result(
        transaction,
        (
            [
                {"job": "install", "package": package_a1 if with_extra else package_a2},
            ]
        ),
    )


def test_solver_resolves_duplicate_dependencies_with_restricted_extras(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
) -> None:
    package.add_dependency(
        Factory.create_dependency("A", {"version": "*", "extras": ["foo"]})
    )

    package_a = get_package("A", "1.0")
    package_b1 = get_package("B", "1.0")
    package_b2 = get_package("B", "2.0")

    dep1 = get_dependency("B", "^1.0", optional=True)
    dep1.marker = parse_marker("sys_platform == 'win32' and extra == 'foo'")
    dep2 = get_dependency("B", "^2.0", optional=True)
    dep2.marker = parse_marker("sys_platform == 'linux' and extra == 'foo'")
    package_a.extras = {canonicalize_name("foo"): [dep1, dep2]}
    package_a.add_dependency(dep1)
    package_a.add_dependency(dep2)

    repo.add_package(package_a)
    repo.add_package(package_b1)
    repo.add_package(package_b2)

    solver = Solver(package, pool, [], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        (
            [
                {"job": "install", "package": package_b1},
                {"job": "install", "package": package_b2},
                {"job": "install", "package": package_a},
            ]
        ),
    )


@pytest.mark.parametrize(
    ("python_versions", "extras", "expected"),
    [
        ("==3.12.*", ["dask"], {"3.12": "2021.3.0"}),
        ("==3.12.*", [], {"3.12": "2021.12.0"}),
        (
            ">=3.6,<3.13",
            ["dask"],
            {"3.6": "2021.12.0", "3.7": "2021.12.0", "3.12": "2021.3.0"},
        ),
    ],
)
def test_solver_applies_python_constraints_with_selected_extras(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
    python_versions: str,
    extras: list[str],
    expected: dict[str, str],
) -> None:
    package.python_versions = python_versions
    package.add_dependency(
        Factory.create_dependency(
            "apache-airflow", {"version": "2.0.2", "extras": extras}
        )
    )
    package.add_dependency(get_dependency("dask", "*"))

    airflow = PackageInfo(
        name="apache-airflow",
        version="2.0.2",
        requires_python="~=3.6",
        requires_dist=[
            'dask (<2021.3.1); python_version > "3.7" and extra == "dask"',
            'dask (>=2.9.0); python_version >= "3.7" and extra == "dask"',
        ],
    ).to_package()
    repo.add_package(airflow)
    repo.add_package(get_package("dask", "2021.3.0"))
    repo.add_package(get_package("dask", "2021.12.0"))

    solved = Solver(package, pool, [], [], io).solve().get_solved_packages()

    for python_version, version in expected.items():
        environment = {
            "python_version": python_version,
            "python_full_version": f"{python_version}.0",
        }
        assert [
            str(candidate.version)
            for candidate, info in solved.items()
            if candidate.name == "dask"
            and info.get_marker({MAIN_GROUP}).validate(environment)
        ] == [version]


@pytest.mark.parametrize(
    ("python_versions", "requirements", "expected"),
    [
        (
            "==3.12.*",
            [
                'leaf>=2; extra == "foo"',
                'leaf<2; extra == "foo" and (python_version < "3.10" or extra == "bar")',
            ],
            {"3.12": "2.0"},
        ),
        (
            ">=3.9,<3.13",
            [
                'leaf<2; extra == "foo" and (python_version < "3.10" or extra == "bar")',
                'leaf>=2; extra == "foo" and python_version >= "3.10" and extra != "bar"',
            ],
            {"3.9": "1.0", "3.12": "2.0"},
        ),
    ],
    ids=["impossible-conflict", "disjoint-pin-markers"],
)
def test_solver_limits_override_markers_to_the_owners_extras(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
    python_versions: str,
    requirements: list[str],
    expected: dict[str, str],
) -> None:
    package.python_versions = python_versions
    package.add_dependency(Dependency.create_from_pep_508("toolkit[all]"))
    repo.add_package(
        PackageInfo(
            name="toolkit",
            version="1.0",
            requires_dist=['toolkit[foo]; extra == "all"', *requirements],
        ).to_package()
    )
    repo.add_package(get_package("leaf", "1.0"))
    repo.add_package(get_package("leaf", "2.0"))

    solved = Solver(package, pool, [], [], io).solve().get_solved_packages()

    for python_version, version in expected.items():
        environment = {
            "python_version": python_version,
            "python_full_version": f"{python_version}.0",
        }
        assert [
            str(candidate.version)
            for candidate, info in solved.items()
            if candidate.name == "leaf"
            and info.get_marker({MAIN_GROUP}).validate(environment)
        ] == [version]


def test_solver_keeps_platform_branches_disjoint_for_dependency_extras(
    solver: Solver,
    package: ProjectPackage,
    repo: Repository,
    create_package: PackageFactory,
) -> None:
    package.add_dependency(get_dependency("toolkit", {"extras": ["all"]}))
    package.add_dependency(get_dependency("consumer"))
    pinned = create_package("lib", "1.0")
    create_package("lib", "2.0")
    toolkit = PackageInfo(
        name="toolkit",
        version="1.0",
        requires_dist=[
            'toolkit[cublas,nvrtc]; extra == "all"',
            'lib==1.0; platform_machine == "x86_64" and extra == "cublas"',
            'lib==1.0; platform_machine == "x86_64" and extra == "nvrtc"',
        ],
    ).to_package()
    repo.add_package(toolkit)
    create_package(
        "consumer",
        dependencies=[Dependency.create_from_pep_508('lib; sys_platform == "linux"')],
    )

    solved = solver.solve().get_solved_packages()

    # The duplicates merge into one requirement, which does not split the solve:
    # lib 2.0 is not selected on other platforms, as with a single requirement.
    assert [candidate for candidate in solved if candidate.name == "lib"] == [pinned]

    (requirement,) = next(
        candidate for candidate in solved if candidate == toolkit
    ).requires
    for extra in ("cublas", "nvrtc"):
        assert requirement.marker.validate(
            {"platform_machine": "x86_64", "extra": {extra}}
        )
    assert not requirement.marker.validate(
        {"platform_machine": "x86_64", "extra": set()}
    )


def test_solver_keeps_leftover_branch_disjoint_for_dependency_extras(
    solver: Solver,
    package: ProjectPackage,
    repo: Repository,
    create_package: PackageFactory,
) -> None:
    package.add_dependency(get_dependency("toolkit", {"extras": ["all"]}))
    package.add_dependency(get_dependency("consumer"))
    x86 = create_package("lib", "1.0")
    arm = create_package("lib", "1.1")
    fallback = create_package("lib", "2.0")
    repo.add_package(
        PackageInfo(
            name="toolkit",
            version="1.0",
            requires_dist=[
                'toolkit[cublas,nvrtc]; extra == "all"',
                'lib==1.0; platform_machine == "x86_64" and extra == "cublas"',
                'lib==1.1; platform_machine == "aarch64" and extra == "nvrtc"',
            ],
        ).to_package()
    )
    create_package(
        "consumer",
        dependencies=[Dependency.create_from_pep_508('lib; sys_platform == "linux"')],
    )

    solved = solver.solve().get_solved_packages()

    for machine, expected in (
        ("x86_64", x86),
        ("aarch64", arm),
        ("ppc64le", fallback),
    ):
        environment = {"sys_platform": "linux", "platform_machine": machine}
        assert {
            candidate
            for candidate, info in solved.items()
            if candidate.name == "lib"
            and info.get_marker({MAIN_GROUP}).validate(environment)
        } == {expected}


def test_solver_keeps_extras_from_different_packages_separate(
    solver: Solver,
    package: ProjectPackage,
    repo: Repository,
    create_package: PackageFactory,
) -> None:
    package.add_dependency(get_dependency("toolkit", {"extras": ["pinned"]}))
    package.add_dependency(get_dependency("consumer", {"extras": ["shared"]}))
    pinned = create_package("lib", "1.0")
    fallback = create_package("lib", "2.0")
    toolkit = PackageInfo(
        name="toolkit",
        version="1.0",
        requires_dist=[
            'lib; extra == "pinned"',
            (
                'lib==1.0; extra == "pinned" and'
                ' (platform_machine == "x86_64" or extra == "shared")'
            ),
        ],
    ).to_package()
    repo.add_package(toolkit)
    essential = create_package("essential")
    consumer = create_package("consumer", extras={"shared": ["essential"]})

    solved = solver.solve().get_solved_packages()

    for machine, expected in (("x86_64", pinned), ("aarch64", fallback)):
        assert {
            candidate
            for candidate, info in solved.items()
            if info.get_marker({MAIN_GROUP}).validate({"platform_machine": machine})
        } == {toolkit, consumer, essential, expected}


def test_solver_keeps_packages_outside_dependency_override_regions(
    solver: Solver, package: ProjectPackage, create_package: PackageFactory
) -> None:
    package.add_dependency(Dependency.create_from_pep_508("toolkit[optimized]"))
    package.add_dependency(get_dependency("common"))
    create_package("common")
    create_package("adapter", extras={"intel": ["intel-lib"], "arm": ["arm-lib"]})
    create_package(
        "toolkit",
        extras={
            "optimized": [
                'adapter[intel]; platform_machine == "x86_64"',
                'adapter[arm]; platform_machine == "aarch64"',
            ],
        },
    )

    solved = solver.solve().get_solved_packages()

    for platform, selected in (
        ("x86_64", {"adapter", "intel-lib"}),
        ("aarch64", {"adapter", "arm-lib"}),
        ("s390x", set()),
    ):
        assert {
            candidate.name
            for candidate, info in solved.items()
            if info.get_marker({MAIN_GROUP}).validate({"platform_machine": platform})
        } == {"toolkit", "common"} | selected


def test_solver_resolves_duplicate_extra_dependencies_missing_from_requires(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
) -> None:
    """
    Same shape as test_solver_resolves_duplicate_dependencies_with_restricted_extras,
    but neither same-named dependency is added to package_a's own `requires`
    (only `extras`), simulating a package reused from the lock file whose
    `requires` was pruned down to whatever extras were active during an
    earlier resolution (regression test for #10314).
    """
    package.add_dependency(
        Factory.create_dependency(
            "A", {"url": "https://example.org", "extras": ["foo"]}
        )
    )

    package_a = Package("A", "1.0", source_type="url", source_url="https://example.org")
    package_b1 = get_package("B", "1.0")
    package_b2 = get_package("B", "2.0")

    dep1 = get_dependency("B", "^1.0", optional=True)
    dep1.marker = parse_marker("sys_platform == 'win32' and extra == 'foo'")
    dep2 = get_dependency("B", "^2.0", optional=True)
    dep2.marker = parse_marker("sys_platform == 'linux' and extra == 'foo'")
    package_a.extras = {canonicalize_name("foo"): [dep1, dep2]}

    repo.add_package(package_b1)
    repo.add_package(package_b2)

    solver = Solver(package, pool, [], [package_a], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        (
            [
                {"job": "install", "package": package_b1},
                {"job": "install", "package": package_b2},
                {"job": "install", "package": package_a},
            ]
        ),
    )


def test_solver_resolves_optional_dependencies_and_group_with_extras(
    package: ProjectPackage,
    pool: RepositoryPool,
    repo: Repository,
    io: NullIO,
) -> None:
    """Regression test for https://github.com/python-poetry/poetry/issues/10447."""
    dep_alchemy = get_dependency("A", "*", optional=True)
    dep_alchemy._in_extras = [canonicalize_name("alchemy")]
    dep_databases = get_dependency("A", "*", optional=True)
    dep_databases._in_extras = [canonicalize_name("databases")]
    package.extras = {
        canonicalize_name("alchemy"): [dep_alchemy],
        canonicalize_name("databases"): [dep_databases],
    }
    package.add_dependency(dep_alchemy)
    package.add_dependency(dep_databases)
    package.add_dependency(
        Factory.create_dependency(
            "A", {"version": "*", "extras": ["mypy"]}, groups=["test"]
        )
    )

    package_a = get_package("A", "1.0")
    package_a.extras = {canonicalize_name("mypy"): []}
    repo.add_package(package_a)

    solver = Solver(package, pool, [], [], io)
    transaction = solver.solve()

    check_solver_result(
        transaction,
        [{"job": "install", "package": package_a}],
    )


def test_solver_logs_age_filtered_versions_on_failure(
    mocker: MockerFixture, pool: RepositoryPool, solver: Solver
) -> None:
    """
    When the solver fails with a SolverProblemError, it should call
    RepositoryPool.log_age_filtered_versions(level="warning", reset=True).
    """
    log_age_filtered_versions_spy = mocker.spy(pool, "log_age_filtered_versions")

    # Force a SolverProblemError from solve()
    mock_solve = mocker.patch.object(
        solver, "_solve", side_effect=SolverProblemError(mocker.MagicMock())
    )

    with pytest.raises(SolverProblemError):
        solver.solve()

    mock_solve.assert_called_once()
    log_age_filtered_versions_spy.assert_called_once_with(level="warning", reset=True)


def test_solver_logs_age_filtered_versions_on_success(
    mocker: MockerFixture, pool: RepositoryPool, solver: Solver
) -> None:
    """
    When the solver succeeds, it should call
    RepositoryPool.log_age_filtered_versions(level="info", reset=True).
    """
    log_age_filtered_versions_spy = mocker.spy(pool, "log_age_filtered_versions")
    mocker.patch.object(solver, "_solve", return_value=mocker.MagicMock())

    solver.solve()

    log_age_filtered_versions_spy.assert_called_once_with(level="info", reset=True)
