from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from poetry.mixology.set_relation import SetRelation


if TYPE_CHECKING:
    from poetry.core.constraints.version import VersionConstraint
    from poetry.core.packages.dependency import Dependency


@dataclass(frozen=True, slots=True)
class Term:
    """Require or exclude a set of versions. Excluding versions doesn't
    require the package to be installed.
    """

    variable: str
    constraint: VersionConstraint
    positive: bool

    @property
    def inverse(self) -> Term:
        return Term(self.variable, self.constraint, not self.positive)

    def relation(self, other: Term) -> str:
        if self.variable != other.variable:
            raise ValueError(f"{other} should refer to {self.variable}")

        left, right = self.constraint, other.constraint
        if self.positive:
            if right.allows_all(left):
                return SetRelation.SUBSET if other.positive else SetRelation.DISJOINT
            if left.intersect(right).is_empty():
                return SetRelation.DISJOINT if other.positive else SetRelation.SUBSET
        elif left.allows_all(right):
            return SetRelation.DISJOINT if other.positive else SetRelation.SUBSET
        return SetRelation.OVERLAPPING

    def intersect(self, other: Term) -> Term | None:
        if self.variable != other.variable:
            raise ValueError(f"{other} should refer to {self.variable}")

        if self.positive and other.positive:
            constraint = self.constraint.intersect(other.constraint)
        elif self.positive:
            constraint = self.constraint.difference(other.constraint)
        elif other.positive:
            constraint = other.constraint.difference(self.constraint)
        else:
            return Term(self.variable, self.constraint.union(other.constraint), False)

        return None if constraint.is_empty() else Term(self.variable, constraint, True)

    def difference(self, other: Term) -> Term | None:
        return self.intersect(other.inverse)


@dataclass(frozen=True, eq=False, slots=True)
class LabeledTerm:
    """A term and the original request used to look up packages and explain errors."""

    term: Term
    dependency: Dependency

    @classmethod
    def from_dependency(cls, dependency: Dependency, positive: bool) -> LabeledTerm:
        return cls(
            Term(dependency.complete_name, dependency.constraint, positive), dependency
        )

    @property
    def inverse(self) -> LabeledTerm:
        return LabeledTerm(self.term.inverse, self.dependency)

    def with_term(self, term: Term) -> LabeledTerm:
        return LabeledTerm(term, self.dependency.with_constraint(term.constraint))

    def satisfies(self, other: LabeledTerm) -> bool:
        return (
            self.term.variable == other.term.variable
            and self.term.relation(other.term) == SetRelation.SUBSET
        )

    def __str__(self) -> str:
        prefix = "" if self.term.positive else "not "
        return f"{prefix}{self.dependency}"
