from __future__ import annotations

import functools
import itertools

from enum import IntEnum
from typing import TYPE_CHECKING

from poetry.core.packages.package import Package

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
from poetry.packages import DependencyPackage
from poetry.puzzle.dependency_cache import DependencyCache
from poetry.puzzle.exceptions import OverrideNeededError


if TYPE_CHECKING:
    from collections.abc import Iterator

    from poetry.core.packages.dependency import Dependency
    from poetry.core.packages.project_package import ProjectPackage
    from poetry.core.version.markers import BaseMarker

    from poetry.mixology.result import SolverResult
    from poetry.puzzle.provider import Provider


class Reachability(DerivedFact):
    def __init__(self, name: str, marker: BaseMarker, index: int) -> None:
        super().__init__(f"|{name}|{index}", "*")
        self._description = f"{name} under {marker}" if not marker.is_any() else name

    def __str__(self) -> str:
        return self._description


class SourceChangedError(Exception):
    """A new requester invalidates a previous assumption about available sources."""


class SourceChoice(DerivedFact):
    def __init__(self, name: str, index: int, description: str) -> None:
        super().__init__(f"|source|{name}", str(index))
        self._description = description

    def __str__(self) -> str:
        return self._description


class Index(Package):
    """The default source decision, never part of the lock."""

    def __init__(self, name: str) -> None:
        self.choice = SourceChoice(name, 0, f"{name} from the index")
        super().__init__(self.choice.name, "0")

    def to_dependency(self) -> Dependency:
        return self.choice


class Sources:
    """One choice for all extras. Only the index may be chosen by default.

    A direct origin needs an implication from a requesting package. Its
    ordinal is local to this solve, not part of the package version.
    """

    def __init__(self, name: str) -> None:
        self.index = Index(name)
        self.default = LabeledTerm.from_dependency(self.index.to_dependency(), True)
        self.origins: dict[LabeledTerm, Dependency] = {}
        self.requesters: set[Dependency] = set()

    def require(self, dep: Dependency) -> LabeledTerm:
        for pin, origin in self.origins.items():
            if (
                origin.is_same_source_as(dep)
                and (origin.source_name or "").casefold()
                == (dep.source_name or "").casefold()
            ):
                return pin
        description = (
            f"{dep.name} from {dep.source_name}"
            if dep.source_name
            else str(dep.without_features())
        )
        pin = LabeledTerm.from_dependency(
            SourceChoice(dep.name, len(self.origins) + 1, description),
            True,
        )
        self.origins[pin] = dep
        return pin

    def active(self, solution: PartialSolution) -> LabeledTerm | None:
        return next((pin for pin in self.origins if solution.satisfies(pin)), None)

    def blocked(self, solution: PartialSolution) -> bool:
        return solution.satisfies(self.default.inverse) and not self.active(solution)

    def guard(self, solution: PartialSolution) -> LabeledTerm:
        return self.active(solution) or self.default


class Preference(IntEnum):
    """
    Preference is one of the criteria for choosing which dependency to solve
    first. A higher value means that there are "more options" to satisfy
    a dependency. A lower value takes precedence.
    """

    DIRECT_ORIGIN = 0
    NO_CHOICE = 1
    USE_LATEST = 2
    LOCKED = 3
    DEFAULT = 4


CompKey = tuple[Preference, int, bool, int]


class ResolutionModel:
    """Translate Poetry requests and available candidates into solver facts."""

    def __init__(self, provider: Provider) -> None:
        self._provider = provider
        # Remember which releases can request a source across marker splits.
        # Only a fact on the current trail can activate it.
        self._sources = {name: Sources(name) for name in provider.origin_requesters}

    def solve(self, root: ProjectPackage) -> SolverResult:
        while True:
            try:
                return VersionSolver(root, self).solve()
            except SourceChangedError:
                # Discard proofs that assumed a closed catalogue.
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
        self._get_comp_key_cached = functools.cache(self._get_comp_key)
        self._reachability: dict[str, dict[BaseMarker, LabeledTerm]] = {}
        self._closed_sources: set[str] = set()

    def backtrack(self, level: int) -> None:
        self._dependency_cache.clear_level(level)

    def debug(self, text: str) -> None:
        self._provider.debug(text, self._solution.attempted_solutions)

    def selected(self) -> dict[str, Package]:
        return {
            p.complete_name: p
            for p in self._solution.decisions
            if not isinstance(p, Index)
        }

    def check_selection(
        self, selected: dict[str, Package], unsatisfied: list[Dependency]
    ) -> Incompatibility | None:
        missed = self._check_selection(selected)
        if unsatisfied and (
            missed is None
            or any(self._solution.satisfies(t.inverse) for t in missed.terms)
        ):
            missed = self._no_available_source(unsatisfied)
        return missed

    def _get_comp_key(self, dependency: Dependency) -> CompKey:
        """
        Returns a tuple of
        - preference
        - num_deps_upper_bound
        - has_deps
        - num_packages
        that serves as priority for choosing the next package to resolve.
        (A lower value takes precedence.)

        In order to provide results that are as deterministic as possible
        and consistent between `poetry lock` and `poetry update`, the return value
        of two different dependencies should not be equal if possible.

        ## preference

        See Preference class.

        ## num_deps_upper_bound

        A dependency with an upper bound is more likely to cause conflicts. Therefore,
        a package with more dependencies with upper bounds should be chosen first.

        ## has_deps

        A package with dependencies should be chosen first
        because a package without dependencies is less likely to cause conflicts.

        ## num_packages

        The original algorithm proposes to prefer packages with as few remaining
        versions as possible, so that if a conflict is necessary it's forced quickly.
        https://github.com/dart-lang/pub/blob/master/doc/solver.md#decision-making
        However, this leads to the famous boto3 vs. urllib3 issue, so we prefer
        packages with more remaining versions (see
        https://github.com/python-poetry/poetry/pull/8255#issuecomment-1657198242
        for more details).
        """
        preference = Preference.DEFAULT

        # Direct origin dependencies must be handled first: we don't want to resolve
        # a regular dependency for some package only to find later that we had a
        # direct-origin dependency.
        if dependency.is_direct_origin():
            preference = Preference.DIRECT_ORIGIN

        packages: list[DependencyPackage] = []
        use_latest = dependency.name in self._provider.use_latest
        if not use_latest:
            locked = self._provider.get_locked(dependency)
            if locked:
                if preference == Preference.DEFAULT:
                    preference = Preference.LOCKED
                packages = [locked]

        if not packages:
            packages = self._dependency_cache.search_for(
                dependency, self._solution.decision_level
            )
        num_packages = len(packages)
        if packages:
            package = packages[0].package
            if package.is_root():
                relevant_dependencies = package.all_requires
            else:
                if preference != Preference.LOCKED and not package.is_direct_origin():
                    # We have to get the package from the pool,
                    # otherwise `requires` will be empty.
                    #
                    # We might need `package.source_reference` as fallback
                    # for transitive dependencies without a source
                    # if there is a top-level dependency
                    # for the same package with an explicit source.
                    for repo in (dependency.source_name, package.source_reference):
                        try:
                            package = self._provider.get_package_from_pool(
                                package.pretty_name,
                                package.version,
                                repository_name=repo,
                            )
                        except Exception:  # noqa: BLE001, S110
                            pass
                        else:
                            break

                relevant_dependencies = [
                    r
                    for r in package.requires
                    if not r.in_extras
                    or any(extra in dependency.extras for extra in r.in_extras)
                ]
            has_deps = bool(relevant_dependencies)
            num_deps_upper_bound = sum(
                1 for d in relevant_dependencies if d.constraint.has_upper_bound()
            )
        else:
            has_deps = False
            num_deps_upper_bound = 0

        if preference == Preference.DEFAULT:
            # An empty index does not exclude a direct origin found later.
            if num_packages == 1 or (not num_packages and dependency.source_name):
                preference = Preference.NO_CHOICE
            elif use_latest:
                preference = Preference.USE_LATEST
        return preference, -num_deps_upper_bound, not has_deps, -num_packages

    def choose_next(self, unsatisfied: list[Dependency]) -> Dependency | None:
        """
        Chooses the next package to resolve.
        """
        # Let other decisions introduce a direct requirement before
        # concluding that a package with no index candidates is missing.
        if self._sources:
            unsatisfied = [
                dep
                for dep in unsatisfied
                if dep.name not in self._sources
                or not self._sources[dep.name].blocked(self._solution)
            ]
            if not unsatisfied:
                return None

        # After backtracking, give the paths that constrained a package a
        # chance to be selected before trying another release of that package.
        if self._reachability or self._sources:
            other = [
                d
                for d in unsatisfied
                if d.is_direct_origin()
                or (
                    d.complete_name not in self._reachability
                    and d.name not in self._sources
                )
            ]
            if other:
                unsatisfied = other
        return min(unsatisfied, key=self._get_comp_key_cached)

    def _source_for(self, dep: Dependency, parent: LabeledTerm) -> LabeledTerm:
        if dep.name not in self._sources:
            self._sources[dep.name] = Sources(dep.name)
        sources = self._sources[dep.name]
        if parent.dependency not in sources.requesters:
            sources.requesters.add(parent.dependency)
            if dep.name in self._closed_sources:
                raise SourceChangedError
        return sources.require(dep)

    def _no_available_source(self, blocked: list[Dependency]) -> Incompatibility:
        self._closed_sources.update(d.name for d in blocked)
        for dep in blocked:
            sources = self._sources[dep.name]
            absent = [LabeledTerm.from_dependency(d, False) for d in sources.requesters]
            if not absent:
                absent = self._other_parent_versions(dep)
            if absent and all(self._solution.satisfies(t) for t in absent):
                return Incompatibility(
                    [
                        LabeledTerm.from_dependency(dep, True),
                        sources.default.inverse,
                        *absent,
                    ],
                    IncompatibilityCauseError(),
                )

        # An unselected parent is not necessarily excluded. Only reject this
        # dead end: at least one remaining package needs an index candidate
        # before it can request any other source.
        terms = [
            LabeledTerm.from_dependency(p.to_dependency(), True)
            for p in self._solution.decisions
        ]
        for dep in blocked:
            terms.extend(
                [
                    LabeledTerm.from_dependency(dep, True),
                    self._sources[dep.name].default.inverse,
                ]
            )
        return Incompatibility(terms, IncompatibilityCauseError())

    def _other_parent_versions(self, dep: Dependency) -> list[LabeledTerm]:
        """Account for sources seen only in sibling branches without
        enumerating every version of unrelated packages.
        """
        selected = self.selected()
        parents = {}
        for requester in self._provider.origin_requesters[dep.name]:
            name = requester.complete_name
            parent = selected.get(name)
            if parent is None or requester.version.allows(parent.version):
                return []
            parents[name] = LabeledTerm.from_dependency(parent.to_dependency(), True)
        return list(parents.values())

    def _facts(
        self, candidate: DependencyPackage, guards: list[LabeledTerm]
    ) -> list[Incompatibility]:
        package = candidate.package
        parent = LabeledTerm.from_dependency(package.to_dependency(), True)
        if not package.is_root() and not self._provider.supports_python(
            package, candidate.dependency.transitive_marker
        ):
            return [self._unsupported_python(package, parent, guards)]
        facts: list[Incompatibility] = []
        for dep in package.all_requires if package.is_root() else package.requires:
            marker = dep.transitive_marker
            if marker.is_empty():
                # A conditional path can disappear on backtracking. Only an
                # unconditional edge follows from the parent version alone.
                if not dep.marker.is_any():
                    continue
                marker = dep.marker
            if self._provider.unavailable_origin(dep):
                # The origin itself cannot satisfy the request. Reject the
                # parent without introducing a source choice for this edge.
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
        cause = DependencyCauseError(marker)
        if (
            dep.is_direct_origin() or dep.source_name
        ) and dep.name != parent.dependency.name:
            pin = self._source_for(dep, parent)
            yield Incompatibility([parent, *guards, pin.inverse], cause)
        yield Incompatibility(
            [parent, LabeledTerm.from_dependency(dep, False), *guards], cause
        )

    def _check_selection(self, selected: dict[str, Package]) -> Incompatibility | None:
        missed = self._provider.check_selection(selected)
        if missed is None:
            return None
        path, package, dep, needed = missed
        # Factor a path into implications. For b -> c -> a, all versions
        # of b that reach c under the same marker share the fact "c is
        # needed here". Backtracking retracts that fact like any other term.
        guards: list[LabeledTerm] = []
        for (parent, _), (child, marker) in itertools.pairwise(path):
            if sources := self._sources.get(parent.name):
                guards.append(sources.guard(self._solution))
            regions = self._reachability.setdefault(child.complete_name, {})
            if marker not in regions:
                fact = Reachability(child.complete_name, marker, len(regions))
                regions[marker] = LabeledTerm.from_dependency(fact, True)
            reached = regions[marker]
            if not self._solution.satisfies(reached):
                return Incompatibility(
                    [
                        LabeledTerm.from_dependency(parent.to_dependency(), True),
                        *guards,
                        reached.inverse,
                    ],
                    DependencyCauseError(marker),
                )
            guards = [reached]
        parent_term = LabeledTerm.from_dependency(package.to_dependency(), True)
        if sources := self._sources.get(package.name):
            guards.append(sources.guard(self._solution))
        if dep is None:
            return self._unsupported_python(package, parent_term, guards)
        for requirement in self._requirements(parent_term, dep, needed, guards):
            if not any(self._solution.satisfies(t.inverse) for t in requirement.terms):
                return requirement
        return None

    def candidate(
        self, dependency: Dependency
    ) -> tuple[Package | None, list[Incompatibility]]:
        guards = []
        if sources := self._sources.get(dependency.name):
            pin = sources.guard(self._solution)
            if not self._solution.satisfies(pin):
                return sources.index, []
            guards.append(pin)
            if pin is not sources.default and not dependency.source_name:
                origin = sources.origins[pin]
                request = origin.with_features(dependency.features).with_constraint(
                    dependency.constraint
                )
                request.transitive_marker = dependency.transitive_marker
                dependency = request
        else:
            self._closed_sources.add(dependency.name)
        locked = self._provider.get_locked(dependency)
        if locked is None:
            packages = self._dependency_cache.search_for(
                dependency, self._solution.decision_level
            )
            package = next(iter(packages), None)

            if package is None:
                # If there are no versions that satisfy the constraint,
                # add an incompatibility that indicates that.
                return None, [
                    Incompatibility(
                        [LabeledTerm.from_dependency(dependency, True), *guards],
                        NoVersionsCauseError(),
                    )
                ]

            # The cached dependency may also be used by an incompatibility.
            candidate_dependency = package.dependency.clone()
            candidate_dependency.transitive_marker = dependency.transitive_marker
            package = DependencyPackage(candidate_dependency, package.package)
        else:
            package = locked

        try:
            package = self._provider.complete_package(package)
        except InvalidCandidateError as error:
            if package.package.is_root():
                raise
            candidate = package.package.with_features(dependency.features)
            return None, [
                Incompatibility(
                    [
                        LabeledTerm.from_dependency(candidate.to_dependency(), True),
                        *guards,
                    ],
                    error,
                )
            ]
        return package.package, self._facts(package, guards)
