from __future__ import annotations

import collections
import functools

from enum import IntEnum
from typing import TYPE_CHECKING

from poetry.packages import DependencyPackage
from poetry.packages import PackageCollection


if TYPE_CHECKING:
    from poetry.core.constraints.version import VersionConstraint
    from poetry.core.packages.dependency import Dependency
    from poetry.core.packages.package import Package

    from poetry.puzzle.provider import Provider


DependencyCacheKey = tuple[
    str, str | None, str | None, str | None, str | None, str | None
]


class Preference(IntEnum):
    DIRECT_ORIGIN = 0
    NO_CHOICE = 1
    USE_LATEST = 2
    LOCKED = 3
    DEFAULT = 4


PriorityKey = tuple[Preference, int, bool, int]


class DependencyCache:
    """Find and rank candidates, reusing earlier searches until we backtrack."""

    def __init__(self, provider: Provider) -> None:
        self._provider = provider

        # Each new constraint narrows the previous list. Undo those changes
        # in reverse order when the solver goes back to an earlier decision.
        self._cache: dict[DependencyCacheKey, list[list[DependencyPackage]]] = (
            collections.defaultdict(list)
        )
        self._cached_dependencies_by_level: dict[int, list[DependencyCacheKey]] = (
            collections.defaultdict(list)
        )

        self._search_for_cached = functools.lru_cache(maxsize=128)(self._search_for)

    def candidates(
        self, dependency: Dependency, level: int
    ) -> tuple[list[DependencyPackage], bool]:
        locked = self._provider.get_locked(dependency)
        if locked is not None:
            return [locked], True
        return self.search_for(dependency, level), False

    def best(self, dependency: Dependency, level: int) -> DependencyPackage | None:
        candidates, locked = self.candidates(dependency, level)
        if not candidates:
            return None
        best = candidates[0]
        if locked:
            return best
        # The same search may have been made for a different set of environments.
        request = best.dependency.clone()
        request.transitive_marker = dependency.transitive_marker
        return DependencyPackage(request, best.package)

    def priority(self, dependency: Dependency, level: int) -> PriorityKey:
        """Prefer packages whose dependencies are likely to cause conflicts."""
        candidates, locked = self.candidates(dependency, level)
        count = len(candidates)
        if dependency.is_direct_origin():
            preference = Preference.DIRECT_ORIGIN
        elif locked:
            preference = Preference.LOCKED
        elif count < 2:
            preference = Preference.NO_CHOICE
        elif dependency.name in self._provider.use_latest:
            preference = Preference.USE_LATEST
        else:
            preference = Preference.DEFAULT

        requirements = []
        if candidates:
            package = candidates[0].package
            if package.is_root():
                requirements = package.all_requires
            else:
                if not locked and not package.is_direct_origin():
                    package = self._metadata(dependency, package)
                requirements = [
                    dep
                    for dep in package.requires
                    if not dep.in_extras
                    or not dependency.extras.isdisjoint(dep.in_extras)
                ]
        bounded = sum(d.constraint.has_upper_bound() for d in requirements)
        # Break ties in favour of more versions, not fewer (boto3 vs urllib3, #8255).
        return preference, -bounded, not requirements, -count

    def _metadata(self, dependency: Dependency, package: Package) -> Package:
        # Search results may omit dependencies. A transitive request can
        # inherit the root's repository even when it doesn't name one.
        for repo in (dependency.source_name, package.source_reference):
            try:
                return self._provider.get_package_from_pool(
                    package.pretty_name, package.version, repository_name=repo
                )
            except Exception:  # noqa: BLE001, S110
                pass
        return package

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
