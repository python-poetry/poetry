from __future__ import annotations

from bisect import bisect_left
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
        # Follow the global order to undo assignments, and the history of
        # one package to find when it first satisfied a constraint.
        self._assignments: list[Assignment] = []
        self._history: dict[str, list[Assignment]] = {}

        self._decisions: dict[str, Candidate] = {}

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
        name = labeled_term.term.variable
        history = self._history.setdefault(name, [])
        term = labeled_term.term
        if history:
            combined = history[-1].accumulated.intersect(term)
            assert combined is not None
            term = combined

        index = len(self._assignments)
        required_at = index
        request = None
        if (
            term.positive
            and name not in self._decisions
            and not isinstance(labeled_term.dependency, DerivedFact)
        ):
            # Keep the first positive request, narrowing only its versions.
            request = self._unsatisfied.get(name)
            if request is None:
                request = labeled_term.dependency
            else:
                required_at = history[-1].required_at
            if request.constraint != term.constraint:
                request = request.with_constraint(term.constraint)
            self._unsatisfied[name] = request
        else:
            self._unsatisfied.pop(name, None)

        assignment = Assignment(
            labeled_term, self.decision_level, index, cause, term, request, required_at
        )
        self._assignments.append(assignment)
        history.append(assignment)

    def backtrack(self, decision_level: int) -> None:
        """
        Resets the current decision level to decision_level, and removes all
        assignments made after that level.
        """
        self._backtracking = True

        packages = set()
        while (
            self._assignments and self._assignments[-1].decision_level > decision_level
        ):
            removed = self._assignments.pop()
            name = removed.labeled_term.term.variable
            self._history[name].pop()
            self._unsatisfied.pop(name, None)
            packages.add(name)
            if removed.cause is None:
                del self._decisions[name]

        # Unaffected requests stay first. Restore the rest in the order
        # they became required, not the order they were last narrowed.
        pending = []
        for name in packages:
            history = self._history[name]
            if not history:
                del self._history[name]
            elif (request := history[-1].request) is not None:
                pending.append((history[-1].required_at, name, request))
        for _, name, request in sorted(pending):
            self._unsatisfied[name] = request

    def satisfier(self, term: Term) -> Assignment:
        """Find the first assignment that made this term true."""
        history = self._history[term.variable]

        # Each assignment only narrows the choices, so once the term is
        # satisfied it stays satisfied until we backtrack.
        def satisfied(assignment: Assignment) -> bool:
            return (
                assignment.cause is None
                or assignment.accumulated.relation(term) == SetRelation.SUBSET
            )

        index = bisect_left(history, True, key=satisfied)
        if index == len(history):
            raise RuntimeError(f"[BUG] {term} is not satisfied.")
        return history[index]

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
        history = self._history.get(term.variable)
        if not history:
            return SetRelation.OVERLAPPING

        return history[-1].accumulated.relation(term)
