from __future__ import annotations


class PoetryError(Exception):
    pass


class UninterpretableRequirementError(PoetryError):
    """
    A requirement of a package cannot be interpreted because its marker uses an
    unknown environment marker. Ignoring such a requirement would silently drop a
    dependency that may be required at runtime, so the package version it belongs
    to has to be considered unusable.
    """

    def __init__(self, requirement: str, package: str) -> None:
        self.requirement = requirement
        super().__init__(
            f"Unable to interpret requirement ({requirement}) found in {package}"
            " dependencies. It uses an unknown environment marker, so it may rely on a"
            " newer version of the dependency specifiers specification than this"
            " version of Poetry supports."
        )
