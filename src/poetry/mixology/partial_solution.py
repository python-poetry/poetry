from __future__ import annotations

from typing import TYPE_CHECKING

from poetry.core.packages.dependency import Dependency

from poetry.mixology.assignment import Assignment
from poetry.mixology.set_relation import SetRelation


if TYPE_CHECKING:
    from poetry.core.packages.package import Package

    from poetry.mixology.assignment import Candidate
    from poetry.mixology.incompatibility import Incompatibility
    from poetry.mixology.term import LabeledTerm
    from poetry.mixology.term import Term


class DerivedFact(Dependency):
    """A condition the solver can track without looking up a package."""

    def __init__(self, name: str, constraint: str, description: str) -> None:
        super().__init__(name, constraint)
        self._description = description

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

        self._decisions: dict[str, Candidate] = {}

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
    def packages(self) -> dict[str, Package]:
        return {
            name: d.package
            for name, d in self._decisions.items()
            if d.package is not None
        }

    @property
    def decision_level(self) -> int:
        return len(self._decisions)

    @property
    def attempted_solutions(self) -> int:
        return self._attempted_solutions

    @property
    def unsatisfied(self) -> list[Dependency]:
        return list(self._unsatisfied.values())

    def decide(self, candidate: Candidate) -> None:
        # When we make a new decision after backtracking, count an additional
        # attempted solution. If we backtrack multiple times in a row, though, we
        # only want to count one, since we haven't actually started attempting a
        # new solution.
        if self._backtracking:
            self._attempted_solutions += 1

        self._backtracking = False
        self._decisions[candidate.labeled_term.term.variable] = candidate
        self._assign(candidate.labeled_term, None)

    def derive(self, labeled_term: LabeledTerm, cause: Incompatibility) -> None:
        self._assign(labeled_term, cause)

    def _assign(self, labeled_term: LabeledTerm, cause: Incompatibility | None) -> None:
        assignment = Assignment(
            labeled_term, self.decision_level, len(self._assignments), cause
        )
        self._assignments.append(assignment)
        self._register(labeled_term)

    def backtrack(self, decision_level: int) -> None:
        """
        Resets the current decision level to decision_level, and removes all
        assignments made after that level.
        """
        self._backtracking = True

        packages = set()
        while self._assignments[-1].decision_level > decision_level:
            removed = self._assignments.pop(-1)
            name = removed.labeled_term.term.variable
            packages.add(name)
            if removed.cause is None:
                del self._decisions[name]

        # Remove the accumulated constraints for affected packages.
        for package in packages:
            del self._terms[package]
            self._unsatisfied.pop(package, None)

        # Rebuild them in assignment order to preserve solver tie-breaking.
        for assignment in self._assignments:
            if assignment.labeled_term.term.variable in packages:
                self._register(assignment.labeled_term)

    def _register(self, labeled_term: LabeledTerm) -> None:
        name = labeled_term.term.variable
        previous = self._terms.get(name)
        term = (
            labeled_term.term
            if previous is None
            else previous.intersect(labeled_term.term)
        )
        assert term is not None
        self._terms[name] = term

        if (
            not term.positive
            or name in self._decisions
            or isinstance(labeled_term.dependency, DerivedFact)
        ):
            self._unsatisfied.pop(name, None)
            return

        # Keep the first positive request. Other paths are checked against
        # the selected packages, not folded into this request's marker.
        request = self._unsatisfied.get(name, labeled_term.dependency)
        if request.constraint != term.constraint:
            request = request.with_constraint(term.constraint)
        self._unsatisfied[name] = request

    def satisfier(self, term: Term) -> Assignment:
        """
        Returns the first Assignment in this solution such that the sublist of
        assignments up to and including that entry collectively satisfies term.
        """
        assigned_term: Term | None = None

        for assignment in self._assignments:
            current = assignment.labeled_term.term
            if current.variable != term.variable:
                continue
            if assignment.cause is None:
                return assignment

            if assigned_term is None:
                assigned_term = current
            else:
                assigned_term = assigned_term.intersect(current)

            # As soon as we have enough assignments to satisfy term, return them.
            assert assigned_term is not None
            if assigned_term.relation(term) == SetRelation.SUBSET:
                return assignment

        raise RuntimeError(f"[BUG] {term} is not satisfied.")

    def satisfies(self, labeled_term: LabeledTerm) -> bool:
        return self.relation(labeled_term.term) == SetRelation.SUBSET

    def relation(self, term: Term) -> str:
        decision = self._decisions.get(term.variable)
        if decision is not None and decision.package is not None:
            # A requirement for 1 accepts 1+cpu, but choosing 1 does not
            # mean we can satisfy a later requirement for 1+cpu.
            if term.constraint.allows(decision.package.version) == term.positive:
                return SetRelation.SUBSET
            return SetRelation.DISJOINT
        current = self._terms.get(term.variable)
        if current is None:
            return SetRelation.OVERLAPPING

        return current.relation(term)
