from __future__ import annotations

from poetry.core.packages.dependency import Dependency
from poetry.core.packages.package import Package
from poetry.core.version.markers import AnyMarker

from poetry.mixology.incompatibility import Incompatibility
from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.partial_solution import PartialSolution
from poetry.mixology.partial_solution import Reachability
from poetry.mixology.term import Term


def test_unsatisfied_order_after_backtracking() -> None:
    solution = PartialSolution()
    cause = Incompatibility([], DependencyCauseError(AnyMarker()))
    excluded = Dependency("a", "1")
    solution.derive(excluded, False, cause)
    solution.derive(Dependency("b", "*"), True, cause)
    solution.derive(Dependency("c", "*"), True, cause)
    solution.derive(Dependency("d", "*"), True, cause)
    assert [dep.name for dep in solution.unsatisfied] == ["b", "c", "d"]

    solution.decide(Package("b", "1"))
    reached = Term(Reachability("a", AnyMarker(), 0), True)
    solution.derive(reached.dependency, True, cause)
    assert solution.satisfies(reached)
    solution.derive(Dependency("a", "*"), True, cause)
    solution.derive(Dependency("c", ">=2"), True, cause)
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
    assert solution.satisfies(Term(excluded, False))
