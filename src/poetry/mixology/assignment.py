from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from poetry.mixology.incompatibility import Incompatibility
    from poetry.mixology.term import LabeledTerm


@dataclass(frozen=True, slots=True)
class Assignment:
    labeled_term: LabeledTerm
    decision_level: int
    index: int
    cause: Incompatibility | None = None
