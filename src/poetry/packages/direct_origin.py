from __future__ import annotations

import functools

from pathlib import Path
from typing import TYPE_CHECKING

from poetry.config.config import Config
from poetry.inspection.info import PackageInfo
from poetry.inspection.info import PackageInfoError
from poetry.utils.authenticator import get_default_authenticator
from poetry.utils.download import download_file
from poetry.utils.helpers import archive_link
from poetry.utils.helpers import get_file_hash
from poetry.utils.helpers import unpack_sdist
from poetry.vcs.git import Git


if TYPE_CHECKING:
    from poetry.core.packages.package import Package

    from poetry.utils.cache import ArtifactCache


@functools.cache
def _get_package_from_git(
    url: str,
    branch: str | None = None,
    tag: str | None = None,
    rev: str | None = None,
    subdirectory: str | None = None,
    source_root: Path | None = None,
) -> Package:
    source = Git.clone(
        url=url,
        source_root=source_root,
        branch=branch,
        tag=tag,
        revision=rev,
        clean=False,
    )
    revision = Git.get_revision(source)

    path = Path(source.path)
    if subdirectory:
        path = path.joinpath(subdirectory)

    package = DirectOrigin.get_package_from_directory(path)
    package._source_type = "git"
    package._source_url = url
    package._source_reference = rev or tag or branch or "HEAD"
    package._source_resolved_reference = revision
    package._source_subdirectory = subdirectory

    return package


class DirectOrigin:
    def __init__(self, artifact_cache: ArtifactCache) -> None:
        self._artifact_cache = artifact_cache
        config = Config.create()
        self._max_retries = config.get("requests.max-retries", 0)
        self._authenticator = get_default_authenticator()

    @classmethod
    def get_package_from_file(
        cls, file_path: Path, *, subdirectory: str | None = None
    ) -> Package:
        try:
            if subdirectory:
                # A top-level PKG-INFO may describe a different project.
                with unpack_sdist(file_path, subdirectory) as project:
                    package = cls.get_package_from_directory(project)
            else:
                package = PackageInfo.from_path(path=file_path).to_package(
                    root_dir=file_path
                )
        except PackageInfoError:
            raise RuntimeError(
                f"Unable to determine package info from path: {file_path}"
            )

        package.files = [
            {
                "file": file_path.name,
                "hash": "sha256:" + get_file_hash(file_path),
                "size": file_path.stat().st_size,
            }
        ]

        return package

    @classmethod
    def get_package_from_directory(cls, directory: Path) -> Package:
        return PackageInfo.from_directory(path=directory).to_package(root_dir=directory)

    def _download_file(self, url: str, dest: Path) -> None:
        download_file(
            url, dest, session=self._authenticator, max_retries=self._max_retries
        )

    def get_package_from_url(
        self, url: str, *, subdirectory: str | None = None
    ) -> Package:
        link = archive_link(url, subdirectory)
        artifact = self._artifact_cache.get_cached_archive_for_link(
            link, strict=True, download_func=self._download_file
        )

        package = self.get_package_from_file(artifact, subdirectory=subdirectory)
        package._source_type = "url"
        package._source_url = url
        package._source_subdirectory = subdirectory

        return package

    @staticmethod
    def get_package_from_vcs(
        vcs: str,
        url: str,
        branch: str | None = None,
        tag: str | None = None,
        rev: str | None = None,
        subdirectory: str | None = None,
        source_root: Path | None = None,
    ) -> Package:
        if vcs != "git":
            raise ValueError(f"Unsupported VCS dependency {vcs}")

        return _get_package_from_git(
            url=url,
            branch=branch,
            tag=tag,
            rev=rev,
            subdirectory=subdirectory,
            source_root=source_root,
        )
