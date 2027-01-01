from __future__ import annotations

from collections import defaultdict
from collections import deque
from typing import TYPE_CHECKING

from poetry.core.constraints.version import Version
from poetry.core.constraints.version import VersionRange
from poetry.core.constraints.version import parse_constraint

from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.incompatibility_cause import InvalidCandidateError
from poetry.mixology.incompatibility_cause import NoVersionsCauseError
from poetry.mixology.incompatibility_cause import PlatformCauseError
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

    def write(self) -> str:
        facts = self._root.external_incompatibilities
        buffer = self._requirements(facts)
        version_solutions = []
        required_python_version_notification = False
        for incompatibility in facts:
            if isinstance(incompatibility.cause, PythonCauseError):
                required_python_version_notification = True
                root_constraint = parse_constraint(
                    incompatibility.cause.root_python_version
                )
                supported = root_constraint.intersect(incompatibility.cause.supported)
                if not supported.is_empty():
                    version_solutions.append(
                        "For <fg=default;options=bold>"
                        f"{incompatibility.terms[0].dependency.name}</>,"
                        " a possible solution would be to set the"
                        " `<fg=default;options=bold>python</>` property to"
                        f' <fg=yellow>"{supported}"</>'
                    )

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

            buffer.append(
                f"\n  <fg=blue;options=bold>* </>"
                f"<fg=default;options=bold>Check your dependencies' Python requirements</>:"
                f" {description}\n{links}\n",
            )
        return "\n".join(buffer)

    @staticmethod
    def _describe(dep: Dependency) -> str:
        if dep.is_root and dep.name == "-root-":
            return "The build environment"
        if dep.is_root or dep.is_direct_origin() or isinstance(dep, DerivedFact):
            return str(dep)
        text = dep.complete_pretty_name
        if not dep.constraint.is_any():
            text += f" ({dep.pretty_constraint})"
        if dep.source_name:
            text += f" from {dep.source_name}"
        return text

    def _requirements(self, facts: tuple[Incompatibility, ...]) -> list[str]:
        # The solver may use several rules for one dependency. Explain the
        # requirements that led to the conflict, not the intermediate rules.
        roots: deque[str] = deque()
        dependencies: dict[str, list[tuple[str, str]]] = defaultdict(list)
        releases: dict[tuple[str, str, str, str], set[Version]] = defaultdict(set)
        environment: list[str] = []
        unavailable: list[str] = []
        explained = {
            fact.terms[0].term.variable
            for fact in facts
            if fact.terms
            and isinstance(
                fact.cause,
                (DependencyCauseError, InvalidCandidateError, PythonCauseError),
            )
        }
        for fact in facts:
            cause = fact.cause
            if not fact.terms:
                continue
            parent = fact.terms[0].dependency
            if isinstance(cause, DependencyCauseError):
                dep = cause.dependency or fact.terms[1].dependency
                text = self._describe(dep)
                if not cause.marker.is_any() and not isinstance(dep, DerivedFact):
                    text += f" when {cause.marker}"
                if parent.is_root:
                    roots.append(parent.complete_name)
                if (
                    not parent.is_root
                    and not parent.is_direct_origin()
                    and not parent.source_name
                    and isinstance(parent.constraint, Version)
                ):
                    releases[
                        parent.complete_name,
                        parent.complete_pretty_name,
                        dep.complete_name,
                        text,
                    ].add(parent.constraint)
                else:
                    dependencies[parent.complete_name].append(
                        (dep.complete_name, f"{self._describe(parent)} requires {text}")
                    )
            elif isinstance(cause, InvalidCandidateError):
                environment.append(str(cause).replace("\n", "\n    "))
            elif isinstance(cause, PythonCauseError):
                project_python = parse_constraint(cause.root_python_version)
                environment.append(
                    f"{self._describe(parent)} requires Python {cause.python_version},"
                    f" but the project also supports Python {project_python.difference(cause.supported)}"
                )
            elif isinstance(cause, PlatformCauseError):
                environment.append(
                    f"{self._describe(parent)} requires {cause.platform}"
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
                    elif parent.complete_name in explained and all(
                        isinstance(v, Version)
                        for v in VersionRange().difference(parent.constraint).flatten()
                    ):
                        text = f"No other versions of {name} are available"
                    else:
                        text = (
                            f"No version of {name} matches {parent.pretty_constraint}"
                        )
                unavailable.append(text)

        # Do not repeat the same requirement for every release we tried.
        for (key, name, child, text), versions in releases.items():
            if len(versions) > 4:
                label = f"{len(versions)} versions of {name} (from {min(versions)} to {max(versions)})"
            else:
                label = f"{name} ({', '.join(str(v) for v in sorted(versions))})"
            verb = "requires" if len(versions) == 1 else "require"
            dependencies[key].append((child, f"{label} {verb} {text}"))

        # Start with the project's requirements and follow them down to
        # the problem, even if the solver found the problem first.
        reasons = []
        while roots:
            for child, text in dependencies.pop(roots.popleft(), ()):
                reasons.append(text)
                roots.append(child)
        reasons.extend(text for group in dependencies.values() for _, text in group)
        reasons.extend(environment)
        reasons.extend(unavailable)
        if not reasons:
            return ["Version solving failed."]
        return [
            "Version solving failed:",
            *(f"  - {reason}." for reason in dict.fromkeys(reasons)),
        ]
