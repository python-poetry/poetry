from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Sequence

    from poetry.core.packages.dependency import Dependency
    from poetry.core.packages.package import Package

    from poetry.mixology.incompatibility import Incompatibility
    from poetry.mixology.term import LabeledTerm
    from poetry.mixology.term import Term


@dataclass(frozen=True, slots=True)
class Candidate:
    """A choice and its consequences. Some choices, such as which index
    to use, don't add a package to the lock.
    """

    labeled_term: LabeledTerm
    package: Package | None = None
    incompatibilities: Sequence[Incompatibility] = ()


@dataclass(frozen=True, slots=True)
class Assignment:
    labeled_term: LabeledTerm
    decision_level: int
    index: int
    cause: Incompatibility | None
    # The combined constraint and pending request after this assignment.
    accumulated: Term
    request: Dependency | None
    required_at: int
