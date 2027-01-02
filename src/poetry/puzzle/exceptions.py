from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from poetry.mixology.failure import SolveFailureError
    from poetry.puzzle.provider import ResolutionBranch


class SolverProblemError(Exception):
    def __init__(self, error: SolveFailureError) -> None:
        self._error = error

        super().__init__(str(error))

    @property
    def error(self) -> SolveFailureError:
        return self._error


class OverrideNeededError(Exception):
    def __init__(self, *branches: ResolutionBranch) -> None:
        self.branches = branches
