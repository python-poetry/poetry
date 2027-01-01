from __future__ import annotations

import collections
import functools
import itertools
import time

from enum import IntEnum
from typing import TYPE_CHECKING

from poetry.core.packages.dependency import Dependency
from poetry.core.packages.package import Package
from poetry.core.packages.utils.utils import get_python_constraint_from_marker

from poetry.mixology.failure import SolveFailureError
from poetry.mixology.incompatibility import Incompatibility
from poetry.mixology.incompatibility_cause import ConflictCauseError
from poetry.mixology.incompatibility_cause import DependencyCauseError
from poetry.mixology.incompatibility_cause import IncompatibilityCauseError
from poetry.mixology.incompatibility_cause import InvalidCandidateError
from poetry.mixology.incompatibility_cause import NoVersionsCauseError
from poetry.mixology.incompatibility_cause import PythonCauseError
from poetry.mixology.incompatibility_cause import RootCauseError
from poetry.mixology.partial_solution import DerivedFact
from poetry.mixology.partial_solution import PartialSolution
from poetry.mixology.partial_solution import Reachability
from poetry.mixology.result import SolverResult
from poetry.mixology.set_relation import SetRelation
from poetry.mixology.term import LabeledTerm
from poetry.packages import DependencyPackage
from poetry.packages import PackageCollection


if TYPE_CHECKING:
    from collections.abc import Iterator

    from poetry.core.constraints.version import VersionConstraint
    from poetry.core.packages.project_package import ProjectPackage
    from poetry.core.version.markers import BaseMarker

    from poetry.puzzle.provider import Provider
    from poetry.puzzle.provider import ResolutionBranch


_conflict = object()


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

DependencyCacheKey = tuple[
    str, str | None, str | None, str | None, str | None, str | None
]


class DependencyCache:
    """
    A cache of the valid dependencies.

    The key observation here is that during the search - except at backtracking
    - once we have decided that a dependency is invalid, we never need check it
    again.
    """

    def __init__(self, provider: Provider) -> None:
        self._provider = provider

        # self._cache maps a package name to a stack of cached package lists,
        # ordered by the decision level which added them to the cache. This is
        # done so that when backtracking we can maintain cache entries from
        # previous decision levels, while clearing cache entries from only the
        # rolled back levels.
        #
        # In order to maintain the integrity of the cache, `clear_level()`
        # needs to be called in descending order as decision levels are
        # backtracked so that the correct items can be popped from the stack.
        self._cache: dict[DependencyCacheKey, list[list[DependencyPackage]]] = (
            collections.defaultdict(list)
        )
        self._cached_dependencies_by_level: dict[int, list[DependencyCacheKey]] = (
            collections.defaultdict(list)
        )

        self._search_for_cached = functools.lru_cache(maxsize=128)(self._search_for)

    def _search_for(
        self,
        dependency: Dependency,
        source_key: DependencyCacheKey,
        constraint: VersionConstraint,
    ) -> list[DependencyPackage]:
        cache_entries = self._cache[source_key]
        if cache_entries:
            packages = [
                p for p in cache_entries[-1] if constraint.allows(p.package.version)
            ]
        else:
            packages = None

        # provider.search_for() normally does not include pre-release packages
        # (unless requested), but will include them if there are no other
        # eligible package versions for a version constraint.
        #
        # Therefore, if the eligible versions have been filtered down to
        # nothing, we need to call provider.search_for() again as it may return
        # additional results this time.
        if not packages:
            packages = self._provider.search_for(dependency)

        return packages

    def search_for(
        self,
        dependency: Dependency,
        decision_level: int,
    ) -> list[DependencyPackage]:
        dependency = self._provider.with_explicit_source(dependency)
        # Check for a reusable direct origin before reading or writing the
        # repository cache. Two requests with the same key can need different
        # Python versions, and the direct origin may support only one of them.
        if direct_origin := self._provider.get_reusable_direct_origin(dependency):
            return PackageCollection(dependency, [direct_origin])

        source_key = (
            dependency.name,
            dependency.source_name,
            dependency.source_type,
            dependency.source_url,
            dependency.source_reference,
            dependency.source_subdirectory,
        )

        # We could always use dependency.without_features() here,
        # but for performance reasons we only do it if necessary.
        #
        # The candidate cache is keyed by source. The LRU cache also needs
        # the version constraint, since direct-origin dependencies compare
        # equal regardless of their constraints.
        packages = self._search_for_cached(
            dependency.without_features() if dependency.features else dependency,
            source_key,
            dependency.constraint,
        )
        if not self._cache[source_key] or self._cache[source_key][-1] is not packages:
            self._cache[source_key].append(packages)
            self._cached_dependencies_by_level[decision_level].append(source_key)

        if dependency.features and packages:
            # Use the cached dependency so that a possible explicit source is set.
            return PackageCollection(
                packages[0].dependency.with_features(dependency.features), packages
            )

        return packages

    def clear_level(self, level: int) -> None:
        if level in self._cached_dependencies_by_level:
            self._search_for_cached.cache_clear()
            for source_key in self._cached_dependencies_by_level.pop(level):
                self._cache[source_key].pop()


class VersionSolver:
    """
    The version solver that finds a set of package versions that satisfy the
    root package's dependencies.

    See https://github.com/dart-lang/pub/tree/master/doc/solver.md for details
    on how this solver works.
    """

    def __init__(self, root: ProjectPackage, provider: Provider) -> None:
        self._root = root
        self._provider = provider
        # A sibling branch may already have found another source. It can
        # change the search order, but it cannot authorize that source here.
        self._sources = {name: Sources(name) for name in provider.direct_origin_names}
        self._reset()

    def _reset(self) -> None:
        self._dependency_cache = DependencyCache(self._provider)
        self._incompatibilities: dict[str, list[Incompatibility]] = {}
        self._contradicted_incompatibilities: set[Incompatibility] = set()
        self._contradicted_incompatibilities_by_level: dict[
            int, set[Incompatibility]
        ] = collections.defaultdict(set)
        self._solution = PartialSolution()
        self._get_comp_key_cached = functools.cache(self._get_comp_key)
        self._reachability: dict[str, dict[BaseMarker, LabeledTerm]] = {}
        self._closed_sources: set[str] = set()

    @property
    def solution(self) -> PartialSolution:
        return self._solution

    def solve(self) -> SolverResult:
        while True:
            try:
                return self._solve()
            except SourceChangedError:
                self._reset()

    def _solve(self) -> SolverResult:
        """
        Finds a set of dependencies that match the root package's constraints,
        or raises an error if no such set is available.
        """
        start = time.time()
        root_dependency = Dependency(self._root.name, self._root.version)
        root_dependency.is_root = True

        self._add_incompatibility(
            Incompatibility(
                [LabeledTerm.from_dependency(root_dependency, False)], RootCauseError()
            )
        )

        try:
            next: str = self._root.name
            while True:
                self._propagate(next)
                unsatisfied = self._solution.unsatisfied
                # Let other decisions introduce a direct requirement before
                # concluding that a package with no index candidates is missing.
                ready = unsatisfied
                if self._sources:
                    ready = [
                        dep
                        for dep in unsatisfied
                        if dep.name not in self._sources
                        or not self._sources[dep.name].blocked(self._solution)
                    ]
                if ready:
                    next = self._choose_package_version(self._choose_next(ready))
                    continue

                # A later path may activate requirements skipped on the first
                # path. Propagate them without discarding learned facts.
                selected = {
                    p.complete_name: p
                    for p in self._solution.decisions
                    if not isinstance(p, Index)
                }
                missed = self._check_selection(selected)
                if unsatisfied and (
                    missed is None
                    or any(self._solution.satisfies(t.inverse) for t in missed.terms)
                ):
                    missed = self._no_available_source(unsatisfied)
                if missed is None:
                    return self._result(selected)
                self._add_incompatibility(missed)
                next = missed.terms[0].term.variable
        finally:
            self._log(
                f"Version solving took {time.time() - start:.3f} seconds.\n"
                f"Tried {self._solution.attempted_solutions} solutions."
            )

    def _propagate(self, package: str) -> None:
        """
        Performs unit propagation on incompatibilities transitively
        related to package to derive new assignments for _solution.
        """
        changed = {package}
        while changed:
            package = changed.pop()

            # Iterate in reverse because conflict resolution tends to produce more
            # general incompatibilities as time goes on. If we look at those first,
            # we can derive stronger assignments sooner and more eagerly find
            # conflicts.
            for incompatibility in reversed(self._incompatibilities[package]):
                if incompatibility in self._contradicted_incompatibilities:
                    continue

                result = self._propagate_incompatibility(incompatibility)

                if result is _conflict:
                    # If the incompatibility is satisfied by the solution, we use
                    # _resolve_conflict() to determine the root cause of the conflict as
                    # a new incompatibility.
                    #
                    # It also backjumps to a point in the solution
                    # where that incompatibility will allow us to derive new assignments
                    # that avoid the conflict.
                    root_cause = self._resolve_conflict(incompatibility)

                    # Back jumping erases all the assignments we did at the previous
                    # decision level, so we clear [changed] and refill it with the
                    # newly-propagated assignment.
                    changed.clear()
                    result = self._propagate_incompatibility(root_cause)
                    assert result is not None
                    assert result != _conflict
                    assert isinstance(result, str)
                    changed.add(result)
                    break

                if result is not None:
                    assert isinstance(result, str)
                    changed.add(result)

    def _propagate_incompatibility(
        self, incompatibility: Incompatibility
    ) -> str | object | None:
        """
        If incompatibility is almost satisfied by _solution, adds the
        negation of the unsatisfied term to _solution.

        If incompatibility is satisfied by _solution, returns _conflict. If
        incompatibility is almost satisfied by _solution, returns the
        unsatisfied term's package name.

        Otherwise, returns None.
        """
        # The first entry in incompatibility.terms that's not yet satisfied by
        # _solution, if one exists. If we find more than one, _solution is
        # inconclusive for incompatibility and we can't deduce anything.
        unsatisfied = None

        for labeled_term in incompatibility.terms:
            relation = self._solution.relation(labeled_term.term)

            if relation == SetRelation.SUBSET:
                continue
            if relation == SetRelation.DISJOINT:
                # If term is already contradicted by _solution, then
                # incompatibility is contradicted as well and there's nothing new we
                # can deduce from it.
                self._contradicted_incompatibilities.add(incompatibility)
                self._contradicted_incompatibilities_by_level[
                    self._solution.decision_level
                ].add(incompatibility)
                return None
            if unsatisfied is not None:
                return None
            unsatisfied = labeled_term

        # If *all* terms in incompatibility are satisfied by _solution, then
        # incompatibility is satisfied and we have a conflict.
        if unsatisfied is None:
            return _conflict

        self._contradicted_incompatibilities.add(incompatibility)
        self._contradicted_incompatibilities_by_level[
            self._solution.decision_level
        ].add(incompatibility)

        derived = unsatisfied.inverse
        self._log(f"derived: {derived}")
        self._solution.derive(derived, incompatibility)
        return derived.term.variable

    def _resolve_conflict(self, incompatibility: Incompatibility) -> Incompatibility:
        """
        Given an incompatibility that's satisfied by _solution,
        The `conflict resolution`_ constructs a new incompatibility that encapsulates
        the root cause of the conflict and backtracks _solution until the new
        incompatibility will allow _propagate() to deduce new assignments.

        Adds the new incompatibility to _incompatibilities and returns it.

        .. _conflict resolution:
        https://github.com/dart-lang/pub/tree/master/doc/solver.md#conflict-resolution
        """
        self._log(f"conflict: {incompatibility}")

        new_incompatibility = False
        while not incompatibility.is_failure():
            # The term in incompatibility.terms that was most recently satisfied by
            # _solution.
            most_recent_term = None

            # The earliest assignment in _solution such that incompatibility is
            # satisfied by _solution up to and including this assignment.
            most_recent_satisfier = None

            # The difference between most_recent_satisfier and most_recent_term;
            # that is, the versions that are allowed by most_recent_satisfier and not
            # by most_recent_term. This is None if most_recent_satisfier totally
            # satisfies most_recent_term.
            difference = None

            # The decision level of the earliest assignment in _solution *before*
            # most_recent_satisfier such that incompatibility is satisfied by
            # _solution up to and including this assignment plus
            # most_recent_satisfier.
            #
            # Decision level 1 is the level where the root package was selected. It's
            # safe to go back to decision level 0, but stopping at 1 tends to produce
            # better error messages, because references to the root package end up
            # closer to the final conclusion that no solution exists.
            previous_satisfier_level = 1

            for labeled_term in incompatibility.terms:
                satisfier = self._solution.satisfier(labeled_term.term)

                if most_recent_satisfier is None:
                    most_recent_term = labeled_term
                    most_recent_satisfier = satisfier
                elif most_recent_satisfier.index < satisfier.index:
                    previous_satisfier_level = max(
                        previous_satisfier_level, most_recent_satisfier.decision_level
                    )
                    most_recent_term = labeled_term
                    most_recent_satisfier = satisfier
                    difference = None
                else:
                    previous_satisfier_level = max(
                        previous_satisfier_level, satisfier.decision_level
                    )

                if most_recent_term == labeled_term:
                    # If most_recent_satisfier doesn't satisfy most_recent_term on its
                    # own, then the next-most-recent satisfier may be the one that
                    # satisfies the remainder.
                    difference = most_recent_satisfier.labeled_term.term.difference(
                        labeled_term.term
                    )
                    if difference is not None:
                        previous_satisfier_level = max(
                            previous_satisfier_level,
                            self._solution.satisfier(difference.inverse).decision_level,
                        )

            # If most_recent_identifier is the only satisfier left at its decision
            # level, or if it has no cause (indicating that it's a decision rather
            # than a derivation), then incompatibility is the root cause. We then
            # backjump to previous_satisfier_level, where incompatibility is
            # guaranteed to allow _propagate to produce more assignments.

            # using assert to suppress mypy [union-attr]
            assert most_recent_satisfier is not None
            if (
                previous_satisfier_level < most_recent_satisfier.decision_level
                or most_recent_satisfier.cause is None
            ):
                for level in range(
                    self._solution.decision_level, previous_satisfier_level, -1
                ):
                    if level in self._contradicted_incompatibilities_by_level:
                        self._contradicted_incompatibilities.difference_update(
                            self._contradicted_incompatibilities_by_level.pop(level),
                        )
                    self._dependency_cache.clear_level(level)

                self._solution.backtrack(previous_satisfier_level)
                if new_incompatibility:
                    self._add_incompatibility(incompatibility)

                return incompatibility

            # Create a new incompatibility by combining incompatibility with the
            # incompatibility that caused most_recent_satisfier to be assigned. Doing
            # this iteratively constructs an incompatibility that's guaranteed to be
            # true (that is, we know for sure no solution will satisfy the
            # incompatibility) while also approximating the intuitive notion of the
            # "root cause" of the conflict.
            new_terms = [
                labeled_term
                for labeled_term in incompatibility.terms
                if labeled_term != most_recent_term
            ]

            for labeled_term in most_recent_satisfier.cause.terms:
                if (
                    labeled_term.term.variable
                    != most_recent_satisfier.labeled_term.term.variable
                ):
                    new_terms.append(labeled_term)

            # The most_recent_satisfier may not satisfy most_recent_term on its own
            # if there are a collection of constraints on most_recent_term that
            # only satisfy it together. For example, if most_recent_term is
            # `foo ^1.0.0` and _solution contains `[foo >=1.0.0,
            # foo <2.0.0]`, then most_recent_satisfier will be `foo <2.0.0` even
            # though it doesn't totally satisfy `foo ^1.0.0`.
            #
            # In this case, we add `not (most_recent_satisfier \ most_recent_term)` to
            # the incompatibility as well, See the `algorithm documentation`_ for
            # details.
            #
            # .. _algorithm documentation:
            # https://github.com/dart-lang/pub/tree/master/doc/solver.md#conflict-resolution
            if difference is not None:
                new_terms.append(
                    most_recent_satisfier.labeled_term.with_term(difference.inverse)
                )

            incompatibility = Incompatibility(
                new_terms,
                ConflictCauseError(incompatibility, most_recent_satisfier.cause),
            )
            new_incompatibility = True

            partially = "" if difference is None else " partially"
            self._log(
                f"! {most_recent_term} is{partially} satisfied by"
                f" {most_recent_satisfier.labeled_term}"
            )
            self._log(f'! which is caused by "{most_recent_satisfier.cause}"')
            self._log(f"! thus: {incompatibility}")

        overrides = self._recover_from_marker_conflict(incompatibility)
        if overrides is not None:
            # Local import to avoid a circular import with poetry.puzzle.
            from poetry.puzzle.exceptions import OverrideNeededError

            raise OverrideNeededError(*overrides)

        # Preserve the original diagnostic if no alternative worked.
        for fact in incompatibility.external_incompatibilities:
            if isinstance(fact.cause, InvalidCandidateError):
                raise fact.cause
        raise SolveFailureError(incompatibility)

    def _recover_from_marker_conflict(
        self, incompatibility: Incompatibility
    ) -> tuple[ResolutionBranch, ...] | None:
        """
        Split if the requirements behind the failure have no common environment.

        The conflict need not be between two requirements on the same package
        (#5506). For example, one version may require a missing package on Linux
        and another a different missing package on Windows.
        """
        scope = self._provider.branch.marker
        common = scope
        # Python exclusions need not round-trip through PEP 508 markers.
        # Keep them as constraints until a split is actually needed.
        python = self._provider._python_constraint
        python_split = None
        for incompat in incompatibility.external_incompatibilities:
            overlap = common
            remaining = python
            if isinstance(incompat.cause, PythonCauseError):
                remaining = python.difference(incompat.cause.supported)
            elif isinstance(incompat.cause, DependencyCauseError):
                overlap = common.intersect(incompat.cause.marker)
            else:
                continue

            if self._provider._is_relevant_marker(overlap) and remaining.allows_any(
                get_python_constraint_from_marker(overlap)
            ):
                if isinstance(incompat.cause, PythonCauseError) and remaining != python:
                    python_split = incompat.cause.supported
                common = overlap
                python = remaining
                continue

            # Split on a condition that narrowed the common environment.
            if self._provider._is_relevant_marker(scope.intersect(common.invert())):
                return self._provider.branch.split(common)
            if python_split is not None:
                return self._provider.split_by_python(python_split)
            return None
        return None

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

    def _choose_next(self, unsatisfied: list[Dependency]) -> Dependency:
        """
        Chooses the next package to resolve.
        """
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

    def _facts(
        self, package: DependencyPackage, guards: list[LabeledTerm]
    ) -> Iterator[Incompatibility]:
        for fact in self._provider.incompatibilities_for(package):
            if isinstance(fact.cause, DependencyCauseError):
                parent, requirement = fact.terms
                dep = requirement.dependency
                if (
                    dep.is_direct_origin() or dep.source_name
                ) and dep.name != package.package.name:
                    pin = self._source_for(dep, parent)
                    yield Incompatibility([parent, *guards, pin.inverse], fact.cause)
            yield (
                Incompatibility([*fact.terms, *guards], fact.cause) if guards else fact
            )

    def _check_selection(self, selected: dict[str, Package]) -> Incompatibility | None:
        missed = self._provider.check_selection(selected)
        if missed is None:
            return None
        path, incompatibility = missed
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
        terms = list(incompatibility.terms)
        if sources := self._sources.get(terms[0].dependency.name):
            guards.append(sources.guard(self._solution))
        if len(terms) == 2 and (
            terms[1].dependency.is_direct_origin() or terms[1].dependency.source_name
        ):
            pin = self._source_for(terms[1].dependency, terms[0])
            if not self._solution.satisfies(pin):
                terms[1] = pin.inverse
        return Incompatibility([*terms, *guards], incompatibility.cause)

    def _choose_package_version(self, dependency: Dependency) -> str:
        """
        Tries to select a version of a required package.

        Returns the name of the package whose incompatibilities should be
        propagated by _propagate().
        """
        guards = []
        if sources := self._sources.get(dependency.name):
            pin = sources.guard(self._solution)
            if not self._solution.satisfies(pin):
                self._solution.decide(sources.index)
                self._incompatibilities.setdefault(sources.index.name, [])
                return sources.index.name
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
                self._add_incompatibility(
                    Incompatibility(
                        [LabeledTerm.from_dependency(dependency, True), *guards],
                        NoVersionsCauseError(),
                    )
                )

                complete_name = dependency.complete_name
                return complete_name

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
            self._add_incompatibility(
                Incompatibility(
                    [
                        LabeledTerm.from_dependency(candidate.to_dependency(), True),
                        *guards,
                    ],
                    error,
                )
            )
            return dependency.complete_name

        conflict = False
        for incompatibility in self._facts(package, guards):
            self._add_incompatibility(incompatibility)

            # If an incompatibility is already satisfied, then selecting version
            # would cause a conflict.
            #
            # We'll continue adding its dependencies, then go back to
            # unit propagation which will guide us to choose a better version.
            conflict = conflict or all(
                labeled_term.term.variable == dependency.complete_name
                or self._solution.satisfies(labeled_term)
                for labeled_term in incompatibility.terms
            )

        if not conflict:
            self._solution.decide(package.package)
            self._log(
                f"selecting {package.package.complete_name}"
                f" ({package.package.full_pretty_version})"
            )

        complete_name = dependency.complete_name
        return complete_name

    def _result(self, selected: dict[str, Package]) -> SolverResult:
        """
        Creates a #SolverResult from the decisions in _solution
        """
        return SolverResult(
            self._root,
            [p for p in selected.values() if not p.is_root()],
            self._solution.attempted_solutions,
        )

    def _add_incompatibility(self, incompatibility: Incompatibility) -> None:
        self._log(f"fact: {incompatibility}")

        for labeled_term in incompatibility.terms:
            related = self._incompatibilities.setdefault(labeled_term.term.variable, [])
            if incompatibility not in related:
                related.append(incompatibility)

    def _log(self, text: str) -> None:
        self._provider.debug(text, self._solution.attempted_solutions)
