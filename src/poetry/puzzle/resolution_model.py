from __future__ import annotations

import functools
import itertools

from typing import TYPE_CHECKING

from poetry.core.packages.dependency import Dependency

from poetry.mixology.assignment import Candidate
from poetry.mixology.failure import SolveFailureError
from poetry.mixology.incompatibility import Incompatibility
from poetry.mixology.incompatibility_cause import ConflictCauseError
from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.incompatibility_cause import IncompatibilityCauseError
from poetry.mixology.incompatibility_cause import InvalidCandidateError
from poetry.mixology.incompatibility_cause import NoVersionsCauseError
from poetry.mixology.incompatibility_cause import PythonCauseError
from poetry.mixology.partial_solution import DerivedFact
from poetry.mixology.partial_solution import PartialSolution
from poetry.mixology.term import LabeledTerm
from poetry.mixology.version_solver import VersionSolver
from poetry.puzzle.dependency_cache import DependencyCache
from poetry.puzzle.exceptions import OverrideNeededError


if TYPE_CHECKING:
    from collections.abc import Iterator

    from poetry.core.packages.package import Package
    from poetry.core.packages.project_package import ProjectPackage
    from poetry.core.version.markers import BaseMarker

    from poetry.mixology.result import SolverResult
    from poetry.mixology.term import Term
    from poetry.packages import DependencyPackage
    from poetry.puzzle.provider import PackagePath
    from poetry.puzzle.provider import Provider


class SourceChangedError(Exception):
    """A dependency names a source we didn't know about when ruling out versions."""


class PackageSources:
    """The index is the default. Only a requirement can select another source."""

    def __init__(self, name: str) -> None:
        self.variable = f"|source|{name}"
        self.index = self._choice(0, f"{name} from the index")
        self.origins: dict[LabeledTerm, Dependency] = {}
        self.exclusions: dict[Term, LabeledTerm] = {}

    def _choice(self, index: int, description: str) -> LabeledTerm:
        return LabeledTerm.from_dependency(
            DerivedFact(self.variable, str(index), description), True
        )

    def require(self, dep: Dependency) -> LabeledTerm:
        for choice, origin in self.origins.items():
            if (
                origin.is_same_source_as(dep)
                and (origin.source_name or "").casefold()
                == (dep.source_name or "").casefold()
            ):
                return choice
        description = (
            f"{dep.name} from {dep.source_name}"
            if dep.source_name
            else str(dep.without_features())
        )
        choice = self._choice(len(self.origins) + 1, description)
        self.origins[choice] = dep
        return choice

    def request(self, source: LabeledTerm, dep: Dependency) -> Dependency:
        # After backtracking, dep may still name a Git repository even
        # though the package that required it is no longer selected.
        if source is self.index:
            if not dep.is_direct_origin() and not dep.source_name:
                return dep
            request = Dependency(dep.pretty_name, dep.constraint, extras=dep.features)
        else:
            origin = self.origins[source]
            request = origin.with_features(dep.features).with_constraint(dep.constraint)
        request.transitive_marker = dep.transitive_marker
        return request


class ResolutionModel:
    """Propose a package or explain what rules it out."""

    def __init__(self, provider: Provider) -> None:
        self._provider = provider
        self._sources: dict[str, PackageSources] = {}

    def solve(self, root: ProjectPackage) -> SolverResult:
        while True:
            try:
                return VersionSolver(root, self).solve()
            except SourceChangedError:
                # We ruled out versions before learning about another source.
                # Try again with that source in mind.
                continue
            except SolveFailureError as error:
                overrides = self._provider.recover_from_marker_conflict(
                    error.incompatibility
                )
                if overrides is not None:
                    raise OverrideNeededError(*overrides) from error
                for fact in error.incompatibility.external_incompatibilities:
                    if isinstance(fact.cause, InvalidCandidateError):
                        raise fact.cause from error
                raise

    def start(self, solution: PartialSolution) -> None:
        self._solution = solution
        self._dependency_cache = DependencyCache(self._provider)
        self._priority = functools.cache(
            lambda dep: self._dependency_cache.priority(dep, solution.decision_level)
        )
        self._reachability: dict[str, dict[BaseMarker, LabeledTerm]] = {}
        # For these packages we've ruled out versions assuming we knew
        # every way to get them. A new source can change that conclusion.
        self._assumed_complete: set[str] = set()
        self._has_deferred_sources = False

    def backtrack(self, level: int) -> None:
        self._dependency_cache.clear_level(level)

    def debug(self, text: str) -> None:
        self._provider.debug(text, self._solution.attempted_solutions)

    def next_step(self) -> Candidate | Incompatibility | None:
        """Return None only when every reachable requirement is satisfied."""
        pending = self._solution.unsatisfied
        if pending:
            return self._candidate(self.choose_next(pending))
        return self._check_selection()

    def choose_next(self, unsatisfied: list[Dependency]) -> Dependency:
        # Try the parent before its dependencies if it might change where
        # we get them or which environments need them.
        preferred = [
            dep
            for dep in unsatisfied
            if dep.is_direct_origin()
            or dep.source_name
            or (
                dep.complete_name not in self._reachability
                and dep.name not in self._sources
            )
        ]
        return min(preferred or unsatisfied, key=self._priority)

    def _source(self, name: str) -> LabeledTerm | None:
        sources = self._sources.get(name)
        if not sources or not sources.origins:
            self._assumed_complete.add(name)
            return None
        return next(filter(self._solution.satisfies, sources.origins), sources.index)

    def _facts(
        self,
        parent: LabeledTerm,
        candidate: DependencyPackage,
        guards: list[LabeledTerm],
    ) -> list[Incompatibility]:
        package = candidate.package
        if not package.is_root() and not self._provider.supports_python(
            package, candidate.dependency.transitive_marker
        ):
            return [self._unsupported_python(package, parent, guards)]
        facts: list[Incompatibility] = []
        for dep in package.all_requires if package.is_root() else package.requires:
            marker = dep.transitive_marker
            if (
                dep.is_direct_origin() or dep.source_name
            ) and dep.name not in self._sources:
                # Remember to check other paths, but only an active requirement
                # can select the source.
                self._sources[dep.name] = PackageSources(dep.name)
            if marker.is_empty():
                # A different parent might still need this package, but
                # not in the environments where this dependency applies.
                if not dep.marker.is_any():
                    if dep.is_direct_origin() or dep.source_name:
                        self._has_deferred_sources = True
                    continue
                marker = dep.marker
            if self._provider.unavailable_origin(dep):
                # This release asks for a version its source can't provide.
                # Another release may ask for the same version elsewhere.
                target = LabeledTerm.from_dependency(dep, True)
                cause = ConflictCauseError(
                    Incompatibility(
                        [parent, target.inverse], DependencyCauseError(marker)
                    ),
                    Incompatibility([target], NoVersionsCauseError()),
                )
                return [Incompatibility([parent, *guards], cause)]
            facts.extend(self._requirements(parent, dep, marker, guards))
        return facts

    def _unsupported_python(
        self, package: Package, parent: LabeledTerm, guards: list[LabeledTerm]
    ) -> Incompatibility:
        return Incompatibility(
            [parent, *guards],
            PythonCauseError(
                package.python_versions,
                str(self._provider.python_constraint),
                package.python_constraint,
            ),
        )

    def _requirements(
        self,
        parent: LabeledTerm,
        dep: Dependency,
        marker: BaseMarker,
        guards: list[LabeledTerm],
    ) -> Iterator[Incompatibility]:
        # The version and source are separate choices, but users declared
        # just one dependency. Keep it for the error message.
        cause = DependencyCauseError(marker, dep)
        if (
            dep.is_direct_origin() or dep.source_name
        ) and dep.name != parent.dependency.name:
            sources = self._sources[dep.name]
            pin = sources.require(dep)
            if parent.term not in sources.exclusions:
                sources.exclusions[parent.term] = parent.inverse
                if dep.name in self._assumed_complete:
                    raise SourceChangedError
            yield Incompatibility([parent, *guards, pin.inverse], cause)
        yield Incompatibility(
            [parent, LabeledTerm.from_dependency(dep, False), *guards], cause
        )

    def _check_selection(
        self, *, source_for: Dependency | None = None
    ) -> Incompatibility | None:
        for missed in self._provider.missed_requirements(
            self._solution.packages, source_for=source_for
        ):
            if requirement := self._missing_requirement(*missed):
                return requirement
        return None

    def _missing_requirement(
        self,
        path: PackagePath,
        package: Package,
        dep: Dependency | None,
        needed: BaseMarker,
    ) -> Incompatibility | None:
        # If several versions of b need c on Windows, they can share the
        # same condition: "c is needed on Windows". If we switch to a version
        # of b that doesn't need c, PubGrub can undo that condition.
        guards: list[LabeledTerm] = []
        for (parent, _), (child, marker) in itertools.pairwise(path):
            if source := self._source(parent.name):
                guards.append(source)
            regions = self._reachability.setdefault(child.complete_name, {})
            if marker not in regions:
                name = child.complete_name
                description = name if marker.is_any() else f"{name} under {marker}"
                fact = DerivedFact(f"|{name}|{len(regions)}", "*", description)
                regions[marker] = LabeledTerm.from_dependency(fact, True)
            reached = regions[marker]
            if not self._solution.satisfies(reached):
                return Incompatibility(
                    [
                        LabeledTerm.from_dependency(parent.to_dependency(), True),
                        *guards,
                        reached.inverse,
                    ],
                    DependencyCauseError(marker, reached.dependency),
                )
            guards = [reached]
        parent_term = LabeledTerm.from_dependency(package.to_dependency(), True)
        if source := self._source(package.name):
            guards.append(source)
        if dep is None:
            return self._unsupported_python(package, parent_term, guards)
        for requirement in self._requirements(parent_term, dep, needed, guards):
            if not any(self._solution.satisfies(t.inverse) for t in requirement.terms):
                return requirement
        return None

    def _candidate(self, dependency: Dependency) -> Candidate | Incompatibility:
        # Another path may now require foo from Git. Check before trying
        # foo from the index: if both provide 1.0 and the index copy has a
        # missing dependency, we could wrongly rule out 1.0 altogether.
        if self._has_deferred_sources:
            missed = self._check_selection(source_for=dependency)
            if missed is not None:
                return missed
        guards = []
        if source := self._source(dependency.name):
            sources = self._sources[dependency.name]
            if self._solution.satisfies(source.inverse):
                # Only mention parent releases we've already ruled out.
                # Otherwise PubGrub could install a parent nobody asked
                # for just to make its Git dependency available.
                self._assumed_complete.add(dependency.name)
                excluded = filter(self._solution.satisfies, sources.exclusions.values())
                return Incompatibility(
                    [
                        LabeledTerm.from_dependency(dependency, True),
                        source.inverse,
                        *excluded,
                    ],
                    IncompatibilityCauseError(),
                )
            if not self._solution.satisfies(source):
                # Try the index, but let PubGrub backtrack on that choice.
                return Candidate(source)
            guards.append(source)
            dependency = sources.request(source, dependency)
        package = self._dependency_cache.best(dependency, self._solution.decision_level)
        if package is None:
            return Incompatibility(
                [LabeledTerm.from_dependency(dependency, True), *guards],
                NoVersionsCauseError(),
            )

        try:
            package = self._provider.complete_package(package)
        except InvalidCandidateError as error:
            if package.package.is_root():
                raise
            candidate = package.package.with_features(dependency.features)
            return Incompatibility(
                [LabeledTerm.from_dependency(candidate.to_dependency(), True), *guards],
                error,
            )
        parent = LabeledTerm.from_dependency(package.package.to_dependency(), True)
        return Candidate(parent, package.package, self._facts(parent, package, guards))
