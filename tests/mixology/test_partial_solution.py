from __future__ import annotations

from poetry.core.constraints.version import parse_constraint
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.package import Package
from poetry.core.packages.vcs_dependency import VCSDependency
from poetry.core.version.markers import AnyMarker
from poetry.core.version.markers import parse_marker

from poetry.mixology.assignment import Candidate
from poetry.mixology.incompatibility import Incompatibility
from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.partial_solution import DerivedFact
from poetry.mixology.partial_solution import PartialSolution
from poetry.mixology.term import LabeledTerm


def test_unsatisfied_order_after_backtracking() -> None:
    solution = PartialSolution()
    cause = Incompatibility([], DependencyCauseError(AnyMarker()))
    excluded = Dependency("a", "1")
    solution.derive(LabeledTerm.from_dependency(excluded, False), cause)
    for name in ("b", "c", "d"):
        solution.derive(LabeledTerm.from_dependency(Dependency(name, "*"), True), cause)
    assert [dep.name for dep in solution.unsatisfied] == ["b", "c", "d"]

    package = Package("b", "1")
    solution.decide(
        Candidate(LabeledTerm.from_dependency(package.to_dependency(), True), package)
    )
    reached = LabeledTerm.from_dependency(
        DerivedFact("|a|0", "*", "a is required"), True
    )
    solution.derive(reached, cause)
    assert solution.satisfies(reached)
    solution.derive(LabeledTerm.from_dependency(Dependency("a", "*"), True), cause)
    solution.derive(LabeledTerm.from_dependency(Dependency("c", ">=2"), True), cause)
    assert solution.unsatisfied == [
        Dependency("c", ">=2"),
        Dependency("d", "*"),
        Dependency("a", "!=1"),
    ]

    solution.backtrack(0)
    assert not solution.satisfies(reached)
    # Only d was unaffected, so it precedes the replayed requirements.
    assert solution.unsatisfied == [
        Dependency("d", "*"),
        Dependency("b", "*"),
        Dependency("c", "*"),
    ]
    assert solution.satisfies(LabeledTerm.from_dependency(excluded, False))


def test_exclusion_does_not_change_the_source_or_marker_of_a_requirement() -> None:
    requirement = Dependency("a", ">=1")
    requirement.transitive_marker = parse_marker("python_version < '3.11'")
    excluded = VCSDependency("a", "git", "https://example.org/a.git")
    excluded.constraint = "2"
    excluded.transitive_marker = parse_marker("python_version >= '3.11'")
    positive = LabeledTerm.from_dependency(requirement, True)
    negative = LabeledTerm.from_dependency(excluded, False)
    cause = Incompatibility([], DependencyCauseError(requirement.transitive_marker))
    for order in ((positive, negative), (negative, positive)):
        solution = PartialSolution()
        for labeled_term in order:
            solution.derive(labeled_term, cause)
        (request,) = solution.unsatisfied
        assert request.constraint == parse_constraint(">=1,!=2")
        assert not request.is_direct_origin()
        assert request.transitive_marker == requirement.transitive_marker
