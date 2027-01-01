from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from poetry.factory import Factory
from poetry.puzzle.provider import IncompatibleConstraintsError
from tests.mixology.helpers import add_to_repo
from tests.mixology.helpers import check_solver_result


if TYPE_CHECKING:
    from poetry.core.packages.project_package import ProjectPackage

    from poetry.repositories import Repository
    from tests.mixology.version_solver.conftest import Provider
    from tests.types import FixtureDirGetter


def test_no_version_matching_constraint(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    root.add_dependency(Factory.create_dependency("foo", "^1.0"))

    add_to_repo(repo, "foo", "2.0.0")
    add_to_repo(repo, "foo", "2.1.3")

    check_solver_result(
        root,
        provider,
        error=(
            "Version solving failed:\n"
            "  - myapp requires foo (^1.0).\n"
            "  - No version of foo matches ^1.0."
        ),
    )


def test_no_version_that_matches_combined_constraints(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    root.add_dependency(Factory.create_dependency("foo", "1.0.0"))
    root.add_dependency(Factory.create_dependency("bar", "1.0.0"))

    add_to_repo(repo, "foo", "1.0.0", deps={"shared": ">=2.0.0 <3.0.0"})
    add_to_repo(repo, "bar", "1.0.0", deps={"shared": ">=2.9.0 <4.0.0"})
    add_to_repo(repo, "shared", "2.5.0")
    add_to_repo(repo, "shared", "3.5.0")

    error = """\
Version solving failed:
  - myapp requires foo (1.0.0).
  - myapp requires bar (1.0.0).
  - foo (1.0.0) requires shared (>=2.0.0 <3.0.0).
  - bar (1.0.0) requires shared (>=2.9.0 <4.0.0).
  - No version of shared matches >=2.9.0,<3.0.0.\
"""

    check_solver_result(root, provider, error=error)


def test_disjoint_constraints(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    root.add_dependency(Factory.create_dependency("foo", "1.0.0"))
    root.add_dependency(Factory.create_dependency("bar", "1.0.0"))

    add_to_repo(repo, "foo", "1.0.0", deps={"shared": "<=2.0.0"})
    add_to_repo(repo, "bar", "1.0.0", deps={"shared": ">3.0.0"})
    add_to_repo(repo, "shared", "2.0.0")
    add_to_repo(repo, "shared", "4.0.0")

    error = """\
Version solving failed:
  - myapp requires foo (1.0.0).
  - myapp requires bar (1.0.0).
  - foo (1.0.0) requires shared (<=2.0.0).
  - bar (1.0.0) requires shared (>3.0.0).\
"""

    check_solver_result(root, provider, error=error)
    check_solver_result(root, provider, error=error)


def test_same_conflict_across_many_releases(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    root.add_dependency(Factory.create_dependency("foo", "*"))
    root.add_dependency(Factory.create_dependency("bar", "1"))
    add_to_repo(repo, "bar", "1")
    for version in range(1, 21):
        add_to_repo(repo, "foo", str(version), deps={"bar": ">=2"})

    check_solver_result(
        root,
        provider,
        error="""\
Version solving failed:
  - myapp requires foo.
  - myapp requires bar (1).
  - 20 versions of foo (from 1 to 20) require bar (>=2).
  - No other versions of foo are available.""",
    )


def test_disjoint_root_constraints(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    root.add_dependency(Factory.create_dependency("foo", "1.0.0"))
    root.add_dependency(Factory.create_dependency("foo", "2.0.0"))

    add_to_repo(repo, "foo", "1.0.0")
    add_to_repo(repo, "foo", "2.0.0")

    error = """\
Incompatible constraints in requirements of myapp (0.0.0):
foo (==1.0.0)
foo (==2.0.0)"""

    with pytest.raises(IncompatibleConstraintsError) as e:
        check_solver_result(root, provider, error=error)

    assert str(e.value) == error


def test_disjoint_root_constraints_path_dependencies(
    root: ProjectPackage,
    provider: Provider,
    repo: Repository,
    fixture_dir: FixtureDirGetter,
) -> None:
    provider.set_package_python_versions("^3.7")
    project_dir = fixture_dir("with_conditional_path_deps")
    dependency1 = Factory.create_dependency("demo", {"path": project_dir / "demo_one"})
    root.add_dependency(dependency1)
    dependency2 = Factory.create_dependency("demo", {"path": project_dir / "demo_two"})
    root.add_dependency(dependency2)

    error = f"""\
Incompatible constraints in requirements of myapp (0.0.0):
demo @ {project_dir.as_uri()}/demo_two (1.2.3)
demo @ {project_dir.as_uri()}/demo_one (1.2.3)"""

    with pytest.raises(IncompatibleConstraintsError) as e:
        check_solver_result(root, provider, error=error)

    assert str(e.value) == error


def test_no_valid_solution(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    root.add_dependency(Factory.create_dependency("a", "*"))
    root.add_dependency(Factory.create_dependency("b", "*"))

    add_to_repo(repo, "a", "1.0.0", deps={"b": "1.0.0"})
    add_to_repo(repo, "a", "2.0.0", deps={"b": "2.0.0"})

    add_to_repo(repo, "b", "1.0.0", deps={"a": "2.0.0"})
    add_to_repo(repo, "b", "2.0.0", deps={"a": "1.0.0"})

    error = """\
Version solving failed:
  - myapp requires b.
  - b (1.0.0) requires a (2.0.0).
  - b (2.0.0) requires a (1.0.0).
  - a (2.0.0) requires b (2.0.0).
  - a (1.0.0) requires b (1.0.0).
  - No other versions of b are available."""

    check_solver_result(root, provider, error=error, tries=2)


def test_package_with_the_same_name_gives_clear_error_message(
    root: ProjectPackage, provider: Provider, repo: Repository
) -> None:
    pkg_name = "a"
    root.add_dependency(Factory.create_dependency(pkg_name, "*"))
    add_to_repo(repo, pkg_name, "1.0.0", deps={pkg_name: "1.0.0"})
    error = f"Package '{pkg_name}' is listed as a dependency of itself."
    check_solver_result(root, provider, error=error)
