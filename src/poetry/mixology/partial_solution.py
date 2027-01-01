from __future__ import annotations

from typing import TYPE_CHECKING

from poetry.core.packages.dependency import Dependency

from poetry.mixology.assignment import Assignment
from poetry.mixology.set_relation import SetRelation


if TYPE_CHECKING:
    from poetry.core.packages.package import Package
    from poetry.core.version.markers import BaseMarker

    from poetry.mixology.incompatibility import Incompatibility
    from poetry.mixology.term import Term


class DerivedFact(Dependency):
    """A derived fact, not a package that needs a version decision."""


class Reachability(DerivedFact):
    def __init__(self, name: str, marker: BaseMarker, index: int) -> None:
        super().__init__(f"|{name}|{index}", "*")
        self._description = f"{name} under {marker}" if not marker.is_any() else name

    def __str__(self) -> str:
        return self._description


class PartialSolution:
    """
    # A list of Assignments that represent the solver's current best guess about
    # what's true for the eventual set of package versions that will comprise the
    # total solution.
    #
    # See:
    # https://github.com/dart-lang/mixology/tree/master/doc/solver.md#partial-solution.
    """

    def __init__(self) -> None:
        # The assignments that have been made so far, in the order they were
        # assigned.
        self._assignments: list[Assignment] = []

        # The decisions made for each package.
        self._decisions: dict[str, Package] = {}

        # The intersection of all assignments for each package.
        self._terms: dict[str, Term] = {}

        # Required packages awaiting a decision, in the order they became
        # required. The solver uses this order to break ties.
        self._unsatisfied: dict[str, Dependency] = {}

        # The number of distinct solutions that have been attempted so far.
        self._attempted_solutions = 1

        # Whether the solver is currently backtracking.
        self._backtracking = False

    @property
    def decisions(self) -> list[Package]:
        return list(self._decisions.values())

    @property
    def decision_level(self) -> int:
        return len(self._decisions)

    @property
    def attempted_solutions(self) -> int:
        return self._attempted_solutions

    @property
    def unsatisfied(self) -> list[Dependency]:
        return list(self._unsatisfied.values())

    def decide(self, package: Package) -> None:
        """
        Adds an assignment of package as a decision
        and increments the decision level.
        """
        # When we make a new decision after backtracking, count an additional
        # attempted solution. If we backtrack multiple times in a row, though, we
        # only want to count one, since we haven't actually started attempting a
        # new solution.
        if self._backtracking:
            self._attempted_solutions += 1

        self._backtracking = False
        self._decisions[package.complete_name] = package

        self._assign(
            Assignment.decision(package, self.decision_level, len(self._assignments))
        )

    def derive(
        self, dependency: Dependency, is_positive: bool, cause: Incompatibility
    ) -> None:
        """
        Adds an assignment of package as a derivation.
        """
        self._assign(
            Assignment.derivation(
                dependency,
                is_positive,
                cause,
                self.decision_level,
                len(self._assignments),
            )
        )

    def _assign(self, assignment: Assignment) -> None:
        self._assignments.append(assignment)
        self._register(assignment)

    def backtrack(self, decision_level: int) -> None:
        """
        Resets the current decision level to decision_level, and removes all
        assignments made after that level.
        """
        self._backtracking = True

        packages = set()
        while self._assignments[-1].decision_level > decision_level:
            removed = self._assignments.pop(-1)
            packages.add(removed.dependency.complete_name)
            if removed.is_decision():
                del self._decisions[removed.dependency.complete_name]

        # Remove the accumulated constraints for affected packages.
        for package in packages:
            del self._terms[package]
            self._unsatisfied.pop(package, None)

        # Rebuild them in assignment order to preserve solver tie-breaking.
        for assignment in self._assignments:
            if assignment.dependency.complete_name in packages:
                self._register(assignment)

    def _register(self, assignment: Assignment) -> None:
        name = assignment.dependency.complete_name
        previous = self._terms.get(name)
        # When excluding versions, retain the metadata of the requirement
        # rather than that of the exclusion.
        if previous is None:
            term: Term | None = assignment
        elif previous.is_positive():
            term = previous.intersect(assignment)
        else:
            term = assignment.intersect(previous)
        assert term is not None
        self._terms[name] = term

        if (
            term.is_positive()
            and name not in self._decisions
            and not isinstance(term.dependency, DerivedFact)
        ):
            self._unsatisfied[name] = term.dependency
        else:
            self._unsatisfied.pop(name, None)

    def satisfier(self, term: Term) -> Assignment:
        """
        Returns the first Assignment in this solution such that the sublist of
        assignments up to and including that entry collectively satisfies term.
        """
        assigned_term: Term | None = None

        for assignment in self._assignments:
            if assignment.dependency.complete_name != term.dependency.complete_name:
                continue

            if not assignment.is_compatible_with(term.dependency):
                if not assignment.is_positive():
                    continue

                assert not term.is_positive()

                return assignment

            if assigned_term is None:
                assigned_term = assignment
            else:
                assigned_term = assigned_term.intersect(assignment)

            # As soon as we have enough assignments to satisfy term, return them.
            assert assigned_term is not None
            if assigned_term.satisfies(term):
                return assignment

        raise RuntimeError(f"[BUG] {term} is not satisfied.")

    def satisfies(self, term: Term) -> bool:
        return self.relation(term) == SetRelation.SUBSET

    def relation(self, term: Term) -> str:
        current = self._terms.get(term.dependency.complete_name)
        if current is None:
            return SetRelation.OVERLAPPING

        return current.relation(term)
