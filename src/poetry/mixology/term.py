from __future__ import annotations

import functools

from typing import TYPE_CHECKING

from poetry.mixology.set_relation import SetRelation


if TYPE_CHECKING:
    from collections.abc import Callable

    from poetry.core.constraints.version import VersionConstraint
    from poetry.core.packages.dependency import Dependency


class Term:
    """
    A statement about a package which is true or false for a given selection of
    package versions.

    See https://github.com/dart-lang/pub/tree/master/doc/solver.md#term.
    """

    def __init__(self, dependency: Dependency, is_positive: bool) -> None:
        self._dependency = dependency
        self._positive = is_positive

    # The caches are created lazily because most terms never need them.
    @functools.cached_property
    def relation(self) -> Callable[[Term], str]:
        return functools.lru_cache(maxsize=None)(self._relation)

    @functools.cached_property
    def intersect(self) -> Callable[[Term], Term | None]:
        return functools.lru_cache(maxsize=None)(self._intersect)

    @property
    def inverse(self) -> Term:
        return Term(self._dependency, not self.is_positive())

    @property
    def dependency(self) -> Dependency:
        return self._dependency

    @property
    def constraint(self) -> VersionConstraint:
        return self._dependency.constraint

    def is_positive(self) -> bool:
        return self._positive

    def satisfies(self, other: Term) -> bool:
        """
        Returns whether this term satisfies another.
        """
        return (
            self.dependency.complete_name == other.dependency.complete_name
            and self.relation(other) == SetRelation.SUBSET
        )

    def _relation(self, other: Term) -> str:
        """
        Returns the relationship between the package versions
        allowed by this term and another.
        """
        if self.dependency.complete_name != other.dependency.complete_name:
            raise ValueError(f"{other} should refer to {self.dependency.complete_name}")

        other_constraint = other.constraint

        if other.is_positive():
            if self.is_positive():
                if not self.is_compatible_with(other.dependency):
                    return SetRelation.DISJOINT

                # foo ^1.5.0 is a subset of foo ^1.0.0
                if other_constraint.allows_all(self.constraint):
                    return SetRelation.SUBSET

                # foo ^2.0.0 is disjoint with foo ^1.0.0
                if not self.constraint.allows_any(other_constraint):
                    return SetRelation.DISJOINT

                return SetRelation.OVERLAPPING
            else:
                if not self.is_compatible_with(other.dependency):
                    return SetRelation.OVERLAPPING

                # not foo ^1.0.0 is disjoint with foo ^1.5.0
                if self.constraint.allows_all(other_constraint):
                    return SetRelation.DISJOINT

                # not foo ^1.5.0 overlaps foo ^1.0.0
                # not foo ^2.0.0 is a superset of foo ^1.5.0
                return SetRelation.OVERLAPPING
        else:
            if self.is_positive():
                if not self.is_compatible_with(other.dependency):
                    return SetRelation.SUBSET

                # foo ^2.0.0 is a subset of not foo ^1.0.0
                if not other_constraint.allows_any(self.constraint):
                    return SetRelation.SUBSET

                # foo ^1.5.0 is disjoint with not foo ^1.0.0
                if (
                    other_constraint.allows_all(self.constraint)
                    # if transitive markers are not equal we have to handle it
                    # as overlapping so that markers are merged later
                    and self.dependency.transitive_marker
                    == other.dependency.transitive_marker
                ):
                    return SetRelation.DISJOINT

                # foo ^1.0.0 overlaps not foo ^1.5.0
                return SetRelation.OVERLAPPING
            else:
                if not self.is_compatible_with(other.dependency):
                    return SetRelation.OVERLAPPING

                # not foo ^1.0.0 is a subset of not foo ^1.5.0
                if self.constraint.allows_all(other_constraint):
                    return SetRelation.SUBSET

                # not foo ^2.0.0 overlaps not foo ^1.0.0
                # not foo ^1.5.0 is a superset of not foo ^1.0.0
                return SetRelation.OVERLAPPING

    def _intersect(self, other: Term) -> Term | None:
        """
        Returns a Term that represents the packages
        allowed by both this term and another
        """
        if self.dependency.complete_name != other.dependency.complete_name:
            raise ValueError(f"{other} should refer to {self.dependency.complete_name}")

        compatible = self.is_compatible_with(other.dependency)

        if self.is_positive() != other.is_positive():
            positive, negative = (self, other) if self.is_positive() else (other, self)
            if not compatible:
                return positive

            # An exclusion narrows the versions, not the source or marker.
            constraint = positive.constraint.difference(negative.constraint)
            if constraint.is_empty():
                return None

            return Term(positive.dependency.with_constraint(constraint), True)

        if not compatible:
            return None

        return self._intersect_same_sign(other)

    def _intersect_same_sign(self, other: Term) -> Term | None:
        if self.is_positive():
            # foo ^1.0.0 ∩ foo >=1.5.0 <3.0.0 → foo ^1.5.0
            constraint = self.constraint.intersect(other.constraint)
        else:
            # not foo ^1.0.0 ∩ not foo >=1.5.0 <3.0.0 → not foo >=1.0.0 <3.0.0
            constraint = self.constraint.union(other.constraint)

        if constraint.is_empty():
            return None

        dependency = self.dependency
        if not dependency.is_direct_origin() and other.dependency.is_direct_origin():
            dependency = other.dependency

        new_dep = dependency.with_constraint(constraint)
        if self.is_positive():
            new_dep.transitive_marker = self.dependency.transitive_marker.union(
                other.dependency.transitive_marker
            )
        return Term(new_dep, self.is_positive())

    def difference(self, other: Term) -> Term | None:
        """
        Returns a Term that represents packages
        allowed by this term and not by the other
        """
        return self.intersect(other.inverse)

    def is_compatible_with(self, other: Dependency) -> bool:
        """Whether the requirements can refer to the same package, ignoring versions."""
        source = self.dependency.source_name
        if (
            source
            and other.source_name
            and source.casefold() != other.source_name.casefold()
        ):
            return False

        return (
            self.dependency.is_root
            or other.is_root
            or other.is_same_package_as(self.dependency)
            or (
                # A direct origin can satisfy a version requirement without a
                # named repository.
                self.dependency.complete_name == other.complete_name
                and self.dependency.is_direct_origin() != other.is_direct_origin()
                and not (self.dependency.source_name or other.source_name)
            )
        )

    def __str__(self) -> str:
        prefix = "not " if not self.is_positive() else ""
        return f"{prefix}{self._dependency}"

    def __repr__(self) -> str:
        return f"<Term {self!s}>"
