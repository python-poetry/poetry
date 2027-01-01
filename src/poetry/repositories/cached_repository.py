from __future__ import annotations

from abc import ABC
from abc import abstractmethod
from typing import TYPE_CHECKING
from typing import Any

from packaging.utils import canonicalize_name
from poetry.core.constraints.version import parse_constraint

from poetry.config.config import Config
from poetry.repositories.repository import Repository
from poetry.utils.cache import FileCache


if TYPE_CHECKING:
    from collections.abc import Sequence

    from packaging.utils import NormalizedName
    from poetry.core.constraints.version import Version
    from poetry.core.packages.package import Package
    from poetry.core.packages.package import PackageFile

    from poetry.inspection.info import PackageInfo


class CachedRepository(Repository, ABC):
    CACHE_VERSION = parse_constraint("2.2.0")

    def __init__(
        self, name: str, *, disable_cache: bool = False, config: Config | None = None
    ) -> None:
        super().__init__(name)
        self._disable_cache = disable_cache
        self._cache_dir = (config or Config.create()).repository_cache_directory / name
        self._release_cache: FileCache[dict[str, Any]] = FileCache(path=self._cache_dir)

    @abstractmethod
    def _get_release_info(
        self, name: NormalizedName, version: Version
    ) -> dict[str, Any]: ...

    def get_release_info(self, name: NormalizedName, version: Version) -> PackageInfo:
        """
        Return the release information given a package name and a version.

        The information is returned from the cache if it exists
        or retrieved from the remote server.
        """
        from poetry.inspection.info import PackageInfo

        if self._disable_cache:
            return PackageInfo.load(self._get_release_info(name, version))

        cached = self._release_cache.remember(
            f"{name}:{version}", lambda: self._get_release_info(name, version)
        )

        cache_version = cached.get("_cache_version", "0.0.0")
        if parse_constraint(cache_version) != self.CACHE_VERSION:
            # The cache must be updated
            self._log(
                f"The cache for {name} {version} is outdated. Refreshing.",
                level="debug",
            )
            cached = self._get_release_info(name, version)

            self._release_cache.put(f"{name}:{version}", cached)

        return PackageInfo.load(cached)

    def _store_calculated_hashes(
        self, name: NormalizedName, version: Version, files: Sequence[PackageFile]
    ) -> None:
        """
        Add hashes that had to be calculated to the cached release information,
        so that the files do not have to be downloaded again.
        """
        if self._disable_cache:
            return

        key = f"{name}:{version}"
        cached = self._release_cache.get(key)
        if (
            cached is None
            or parse_constraint(cached.get("_cache_version", "0.0.0"))
            != self.CACHE_VERSION
        ):
            return

        hashes = {f["file"]: f["hash"] for f in files}
        changed = False
        for cached_file in cached.get("files", []):
            if "hash" not in cached_file and cached_file["file"] in hashes:
                cached_file["hash"] = hashes[cached_file["file"]]
                changed = True
        if changed:
            self._release_cache.put(key, cached)

    def package(self, name: str, version: Version) -> Package:
        return self.get_release_info(canonicalize_name(name), version).to_package(
            name=name
        )

    def forget(self, name: str, version: Version) -> None:
        self._release_cache.forget(f"{canonicalize_name(name)}:{version}")
