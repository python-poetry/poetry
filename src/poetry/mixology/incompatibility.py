from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from poetry.mixology.incompatibility_cause import ConflictCauseError
from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.incompatibility_cause import NoVersionsCauseError
from poetry.mixology.incompatibility_cause import PlatformCauseError
from poetry.mixology.incompatibility_cause import PythonCauseError
from poetry.mixology.incompatibility_cause import RootCauseError
from poetry.mixology.partial_solution import DerivedFact


if TYPE_CHECKING:
    from poetry.mixology.incompatibility_cause import IncompatibilityCauseError
    from poetry.mixology.term import LabeledTerm


class Incompatibility:
    def __init__(
        self, terms: list[LabeledTerm], cause: IncompatibilityCauseError
    ) -> None:
        # Remove the root package from generated incompatibilities, since it will
        # always be satisfied. This makes error reporting clearer, and may also
        # make solving more efficient.
        if (
            len(terms) != 1
            and isinstance(cause, ConflictCauseError)
            and any(
                labeled_term.term.positive and labeled_term.dependency.is_root
                for labeled_term in terms
            )
        ):
            terms = [
                labeled_term
                for labeled_term in terms
                if not labeled_term.term.positive or not labeled_term.dependency.is_root
            ]

        if len(terms) != 1 and (
            # Short-circuit in the common case of a two-term incompatibility with
            # two different packages (for example, a dependency).
            len(terms) != 2 or terms[0].term.variable == terms[-1].term.variable
        ):
            # Coalesce multiple terms about the same package if possible.
            by_name: dict[str, LabeledTerm] = {}
            for labeled_term in terms:
                name = labeled_term.term.variable
                if previous := by_name.get(name):
                    value = previous.term.intersect(labeled_term.term)
                    assert value is not None, (
                        f"Package '{name}' is listed as a dependency of itself."
                    )
                    label = previous if previous.term.positive else labeled_term
                    labeled_term = label.with_term(value)
                by_name[name] = labeled_term
            terms = list(by_name.values())

        self._terms = terms
        self._cause = cause

    @property
    def terms(self) -> list[LabeledTerm]:
        return self._terms

    @property
    def cause(self) -> IncompatibilityCauseError:
        return self._cause

    @cached_property
    def external_incompatibilities(self) -> tuple[Incompatibility, ...]:
        """Find the original requirements behind this conflict, in discovery order."""
        pending = [self]
        seen: set[Incompatibility] = set()
        facts = []
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            cause = current.cause
            if isinstance(cause, ConflictCauseError):
                # Visit the conflict before the constraint that explained it.
                pending.extend((cause.other, cause.conflict))
            else:
                facts.append(current)
        return tuple(facts)

    def is_failure(self) -> bool:
        return len(self._terms) == 0 or (
            len(self._terms) == 1 and self._terms[0].dependency.is_root
        )

    def __str__(self) -> str:
        if (
            isinstance(self._cause, DependencyCauseError)
            and len(self._terms) == 2
            and not self._terms[1].term.positive
        ):
            depender = self._terms[0]
            dependee = self._terms[1]
            assert depender.term.positive
            assert not dependee.term.positive

            return (
                f"{self._terse(depender, allow_every=True)} depends on"
                f" {self._terse(dependee)}"
            )
        elif isinstance(self._cause, PythonCauseError):
            assert self._terms[0].term.positive

            text = f"{self._terse(self._terms[0], allow_every=True)} requires "
            text += f"Python {self._cause.python_version}"

            if len(self._terms) > 1:
                parents = " and ".join(
                    self._terse(labeled_term) for labeled_term in self._terms[1:]
                )
                return f"if {parents} then {text}"
            return text
        elif isinstance(self._cause, PlatformCauseError):
            assert len(self._terms) == 1
            assert self._terms[0].term.positive

            text = f"{self._terse(self._terms[0], allow_every=True)} requires "
            text += f"platform {self._cause.platform}"

            return text
        elif isinstance(self._cause, NoVersionsCauseError):
            assert self._terms[0].term.positive

            text = (
                f"no versions of {self._terms[0].dependency.name} match"
                f" {self._terms[0].term.constraint}"
            )
            if len(self._terms) > 1:
                return f"if {self._terms[1]} then {text}"
            return text
        elif isinstance(self._cause, RootCauseError):
            assert len(self._terms) == 1
            assert not self._terms[0].term.positive
            assert self._terms[0].dependency.is_root

            return (
                f"{self._terms[0].dependency.name} is {self._terms[0].term.constraint}"
            )
        elif self.is_failure():
            return "version solving failed"

        if len(self._terms) == 1:
            labeled_term = self._terms[0]
            verb = "forbidden" if labeled_term.term.positive else "required"
            return f"{labeled_term.dependency.name} is {verb}"

        if len(self._terms) == 2:
            first = self._terms[0]
            second = self._terms[1]

            if first.term.positive == second.term.positive:
                if not first.term.positive:
                    return f"either {self._terse(first)} or {self._terse(second)}"

                package1 = (
                    first.dependency.name
                    if first.term.constraint.is_any()
                    else self._terse(first)
                )
                package2 = (
                    second.dependency.name
                    if second.term.constraint.is_any()
                    else self._terse(second)
                )

                return f"{package1} is incompatible with {package2}"

        positive = []
        negative = []

        for labeled_term in self._terms:
            if labeled_term.term.positive:
                positive.append(self._terse(labeled_term))
            else:
                negative.append(self._terse(labeled_term))

        if positive and negative:
            if len(positive) != 1:
                return f"if {' and '.join(positive)} then {' or '.join(negative)}"

            positive_term = next(
                labeled_term
                for labeled_term in self._terms
                if labeled_term.term.positive
            )
            return (
                f"{self._terse(positive_term, allow_every=True)} requires"
                f" {' or '.join(negative)}"
            )
        elif positive:
            return f"one of {' or '.join(positive)} must be false"
        else:
            return f"one of {' or '.join(negative)} must be true"

    def _terse(self, labeled_term: LabeledTerm, allow_every: bool = False) -> str:
        if isinstance(labeled_term.dependency, DerivedFact):
            return str(labeled_term.dependency)
        if allow_every and labeled_term.term.constraint.is_any():
            return f"every version of {labeled_term.term.variable}"

        if labeled_term.dependency.is_root:
            pretty_name: str = labeled_term.dependency.pretty_name
            return pretty_name

        if labeled_term.dependency.source_type:
            return str(labeled_term.dependency)
        pretty_name = labeled_term.dependency.complete_pretty_name
        return f"{pretty_name} ({labeled_term.dependency.pretty_constraint})"

    def __repr__(self) -> str:
        return f"<Incompatibility {self!s}>"
