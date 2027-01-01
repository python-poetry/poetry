from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from poetry.core.packages.dependency import Dependency
    from poetry.core.packages.package import Package
    from poetry.core.version.markers import BaseMarker

    from poetry.mixology.failure import SolveFailureError


class SolverProblemError(Exception):
    def __init__(
        self, error: SolveFailureError, marker: BaseMarker | None = None
    ) -> None:
        self._error = error

        message = str(error)
        if marker is not None and not marker.is_any():
            message = f"Dependency resolution failed for {marker}:\n\n{message}"
        super().__init__(message)

    @property
    def error(self) -> SolveFailureError:
        return self._error


class OverrideNeededError(Exception):
    def __init__(self, *overrides: dict[Package, dict[str, Dependency]]) -> None:
        self._overrides = overrides

    @property
    def overrides(self) -> tuple[dict[Package, dict[str, Dependency]], ...]:
        return self._overrides
