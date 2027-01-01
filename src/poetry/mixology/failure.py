from __future__ import annotations

from collections import defaultdict
from collections import deque
from typing import TYPE_CHECKING

from poetry.core.constraints.version import Version
from poetry.core.constraints.version import VersionRange
from poetry.core.constraints.version import parse_constraint

from poetry.mixology.incompatibility_cause import ConflictCauseError
from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.incompatibility_cause import NoVersionsCauseError
from poetry.mixology.incompatibility_cause import PythonCauseError
from poetry.mixology.partial_solution import DerivedFact


if TYPE_CHECKING:
    from poetry.core.packages.dependency import Dependency

    from poetry.mixology.incompatibility import Incompatibility


class SolveFailureError(Exception):
    def __init__(self, incompatibility: Incompatibility) -> None:
        self.incompatibility = incompatibility

    @property
    def message(self) -> str:
        return str(self)

    def __str__(self) -> str:
        return _Writer(self.incompatibility).write()


class _Writer:
    def __init__(self, root: Incompatibility) -> None:
        self._root = root
        self._derivations: dict[Incompatibility, int] = {}
        self._lines: list[tuple[str, int | None]] = []
        self._line_numbers: dict[Incompatibility, int] = {}

    def write(self) -> str:
        buffer = []
        version_solutions = []
        required_python_version_notification = False
        facts = list(dict.fromkeys(self._root.external_incompatibilities))
        for incompatibility in facts:
            if isinstance(incompatibility.cause, PythonCauseError):
                root_constraint = parse_constraint(
                    incompatibility.cause.root_python_version
                )
                constraint = parse_constraint(incompatibility.cause.python_version)

                supported = root_constraint.intersect(constraint)
                if not supported.is_empty():
                    version_solutions.append(
                        "For <fg=default;options=bold>"
                        f"{incompatibility.terms[0].dependency.name}</>,"
                        " a possible solution would be to set the"
                        " `<fg=default;options=bold>python</>` property to"
                        f' <fg=yellow>"{supported}"</>'
                    )
                if not required_python_version_notification:
                    buffer.append(
                        "Some packages do not support the project's full Python"
                        f" range ({incompatibility.cause.root_python_version}):"
                    )
                    required_python_version_notification = True

                buffer.append(
                    f"  - {incompatibility.terms[0].dependency.name} requires Python"
                    f" {incompatibility.cause.python_version}, so it will not be"
                    f" installable for Python {root_constraint.difference(constraint)}"
                )

        if required_python_version_notification:
            buffer.append("")

        if any(
            isinstance(labeled_term.dependency, DerivedFact)
            for fact in facts
            for labeled_term in fact.terms
        ):
            buffer.extend(self._requirements(facts))
        elif isinstance(self._root.cause, ConflictCauseError):
            self._count_derivations(self._root)
            self._visit(self._root)
        else:
            self._write(self._root, f"Because {self._root}, version solving failed.")

        padding = (
            0
            if not self._line_numbers
            else len(f"({list(self._line_numbers.values())[-1]}) ")
        )

        last_was_empty = False
        for line in self._lines:
            message = line[0]
            if not message:
                if not last_was_empty:
                    buffer.append("")

                last_was_empty = True
                continue

            last_was_empty = False

            number = line[-1]
            if number is not None:
                message = f"({number})".ljust(padding) + message
            else:
                message = " " * padding + message

            buffer.append(message)
        if required_python_version_notification:
            # Add suggested solution
            links = ",".join(
                f"\n    <fg=blue>https://python-poetry.org/docs/dependency-specification/#{section}</>"
                for section in [
                    "python-restricted-dependencies",
                    "using-environment-markers",
                ]
            )

            description = (
                "The Python requirement can be specified via the"
                " `<fg=default;options=bold>python</>` or"
                " `<fg=default;options=bold>markers</>` properties"
            )
            if version_solutions:
                description += "\n\n    " + "\n".join(version_solutions)

            description = description.strip(" ")

            buffer.append(
                f"\n  <fg=blue;options=bold>* </>"
                f"<fg=default;options=bold>Check your dependencies' Python requirements</>:"
                f" {description}\n{links}\n",
            )
        return "\n".join(buffer)

    @staticmethod
    def _describe(dep: Dependency) -> str:
        if dep.is_root or dep.is_direct_origin() or isinstance(dep, DerivedFact):
            return str(dep)
        text = dep.complete_pretty_name
        if not dep.constraint.is_any():
            text += f" ({dep.pretty_constraint})"
        if dep.source_name:
            text += f" from {dep.source_name}"
        return text

    def _requirements(self, facts: list[Incompatibility]) -> list[str]:
        # The solver may use several rules for one dependency. Explain the
        # requirements that led to the conflict, not the intermediate rules.
        roots: deque[str] = deque()
        dependencies: dict[str, list[tuple[str, str]]] = defaultdict(list)
        python: list[str] = []
        unavailable: list[str] = []
        for fact in facts:
            cause = fact.cause
            parent = fact.terms[0].dependency
            if isinstance(cause, DependencyCauseError):
                dep = cause.dependency or fact.terms[1].dependency
                text = f"{self._describe(parent)} requires {self._describe(dep)}"
                if not cause.marker.is_any() and not isinstance(dep, DerivedFact):
                    text += f" when {cause.marker}"
                if parent.is_root:
                    roots.append(parent.name)
                dependencies[parent.name].append((dep.name, text))
            elif isinstance(cause, PythonCauseError):
                python.append(
                    f"{self._describe(parent)} requires Python {cause.python_version}"
                )
            elif isinstance(cause, NoVersionsCauseError):
                if parent.is_direct_origin():
                    text = f"No matching version was found for {parent}"
                else:
                    name = parent.complete_pretty_name
                    if parent.source_name:
                        name += f" in {parent.source_name}"
                    elif len(fact.terms) > 1:
                        name += " on the index"
                    if parent.constraint.is_any():
                        text = f"No version of {name} is available"
                    elif all(
                        isinstance(v, Version)
                        for v in VersionRange().difference(parent.constraint).flatten()
                    ):
                        text = f"No other versions of {name} are available"
                    else:
                        text = f"No version of {name} matches {parent.constraint}"
                unavailable.append(text)

        # Start with the project's requirements and follow them down to
        # the problem, even if the solver found the problem first.
        reasons = []
        while roots:
            for child, text in dependencies.pop(roots.popleft(), ()):
                reasons.append(text)
                roots.append(child)
        reasons.extend(text for group in dependencies.values() for _, text in group)
        reasons.extend(python)
        reasons.extend(unavailable)
        return [
            "Version solving failed because these requirements conflict:",
            *(f"  - {reason}." for reason in dict.fromkeys(reasons)),
        ]

    def _write(
        self, incompatibility: Incompatibility, message: str, numbered: bool = False
    ) -> None:
        if numbered:
            number = len(self._line_numbers) + 1
            self._line_numbers[incompatibility] = number
            self._lines.append((message, number))
        else:
            self._lines.append((message, None))

    def _visit(
        self,
        incompatibility: Incompatibility,
        conclusion: bool = False,
    ) -> None:
        numbered = conclusion or self._derivations[incompatibility] > 1
        conjunction = "So," if conclusion or incompatibility == self._root else "And"
        incompatibility_string = str(incompatibility)

        cause = incompatibility.cause
        assert isinstance(cause, ConflictCauseError)

        if isinstance(cause.conflict.cause, ConflictCauseError) and isinstance(
            cause.other.cause, ConflictCauseError
        ):
            conflict_line = self._line_numbers.get(cause.conflict)
            other_line = self._line_numbers.get(cause.other)

            if conflict_line is not None and other_line is not None:
                reason = cause.conflict.and_to_string(
                    cause.other, conflict_line, other_line
                )
                self._write(
                    incompatibility,
                    f"Because {reason}, {incompatibility_string}.",
                    numbered=numbered,
                )
            elif conflict_line is not None or other_line is not None:
                if conflict_line is not None:
                    with_line = cause.conflict
                    without_line = cause.other
                    line = conflict_line
                elif other_line is not None:
                    with_line = cause.other
                    without_line = cause.conflict
                    line = other_line

                self._visit(without_line)
                self._write(
                    incompatibility,
                    f"{conjunction} because {with_line!s} ({line}),"
                    f" {incompatibility_string}.",
                    numbered=numbered,
                )
            else:
                single_line_conflict = self._is_single_line(cause.conflict.cause)
                single_line_other = self._is_single_line(cause.other.cause)

                if single_line_other or single_line_conflict:
                    first = cause.conflict if single_line_other else cause.other
                    second = cause.other if single_line_other else cause.conflict
                    self._visit(first)
                    self._visit(second)
                    self._write(
                        incompatibility,
                        f"Thus, {incompatibility_string}.",
                        numbered=numbered,
                    )
                else:
                    self._visit(cause.conflict, conclusion=True)
                    self._lines.append(("", None))

                    self._visit(cause.other)

                    self._write(
                        incompatibility,
                        f"{conjunction} because {cause.conflict!s}"
                        f" ({self._line_numbers[cause.conflict]}),"
                        f" {incompatibility_string}",
                        numbered=numbered,
                    )
        elif isinstance(cause.conflict.cause, ConflictCauseError) or isinstance(
            cause.other.cause, ConflictCauseError
        ):
            derived = (
                cause.conflict
                if isinstance(cause.conflict.cause, ConflictCauseError)
                else cause.other
            )
            ext = (
                cause.other
                if isinstance(cause.conflict.cause, ConflictCauseError)
                else cause.conflict
            )

            derived_line = self._line_numbers.get(derived)
            if derived_line is not None:
                reason = ext.and_to_string(derived, None, derived_line)
                self._write(
                    incompatibility,
                    f"Because {reason}, {incompatibility_string}.",
                    numbered=numbered,
                )
            elif self._is_collapsible(derived):
                derived_cause = derived.cause
                assert isinstance(derived_cause, ConflictCauseError)
                if isinstance(derived_cause.conflict.cause, ConflictCauseError):
                    collapsed_derived = derived_cause.conflict
                    collapsed_ext = derived_cause.other
                else:
                    collapsed_derived = derived_cause.other

                    collapsed_ext = derived_cause.conflict

                self._visit(collapsed_derived)
                reason = collapsed_ext.and_to_string(ext, None, None)
                self._write(
                    incompatibility,
                    f"{conjunction} because {reason}, {incompatibility_string}.",
                    numbered=numbered,
                )
            else:
                self._visit(derived)
                self._write(
                    incompatibility,
                    f"{conjunction} because {ext!s}, {incompatibility_string}.",
                    numbered=numbered,
                )
        else:
            reason = cause.conflict.and_to_string(cause.other, None, None)
            self._write(
                incompatibility,
                f"Because {reason}, {incompatibility_string}.",
                numbered=numbered,
            )

    def _is_collapsible(self, incompatibility: Incompatibility) -> bool:
        if self._derivations[incompatibility] > 1:
            return False

        cause = incompatibility.cause
        assert isinstance(cause, ConflictCauseError)
        if isinstance(cause.conflict.cause, ConflictCauseError) and isinstance(
            cause.other.cause, ConflictCauseError
        ):
            return False

        if not isinstance(cause.conflict.cause, ConflictCauseError) and not isinstance(
            cause.other.cause, ConflictCauseError
        ):
            return False

        complex = (
            cause.conflict
            if isinstance(cause.conflict.cause, ConflictCauseError)
            else cause.other
        )

        return complex not in self._line_numbers

    def _is_single_line(self, cause: ConflictCauseError) -> bool:
        return not isinstance(
            cause.conflict.cause, ConflictCauseError
        ) and not isinstance(cause.other.cause, ConflictCauseError)

    def _count_derivations(self, incompatibility: Incompatibility) -> None:
        if incompatibility in self._derivations:
            self._derivations[incompatibility] += 1
        else:
            self._derivations[incompatibility] = 1
            cause = incompatibility.cause
            if isinstance(cause, ConflictCauseError):
                self._count_derivations(cause.conflict)
                self._count_derivations(cause.other)
