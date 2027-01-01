from __future__ import annotations

import collections
import functools

from typing import TYPE_CHECKING

from poetry.packages import DependencyPackage
from poetry.packages import PackageCollection


if TYPE_CHECKING:
    from poetry.core.constraints.version import VersionConstraint
    from poetry.core.packages.dependency import Dependency

    from poetry.puzzle.provider import Provider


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
