from __future__ import annotations

import logging
import re
import urllib.parse

from collections import defaultdict
from functools import cached_property
from typing import TYPE_CHECKING
from typing import ClassVar

from packaging.utils import canonicalize_name
from poetry.core.constraints.version import Version
from poetry.core.packages.package import Package
from poetry.core.packages.utils.utils import splitext
from poetry.core.version.exceptions import InvalidVersionError

from poetry.utils.patterns import sdist_file_re
from poetry.utils.patterns import wheel_file_re


if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from packaging.utils import NormalizedName
    from poetry.core.packages.utils.link import Link

    # This cache stores factories that build a Link on demand, so that Links are
    # only constructed for the (few) versions actually retrieved rather than for
    # every file listed by the repository.
    LinkFactory = Callable[[], Link]
    LinkFactoryCache = defaultdict[
        NormalizedName, defaultdict[Version, list[LinkFactory]]
    ]
    # This cache stores link objects so that Links are only constructed once
    # for versions that are retrieved multiple times.
    LinkCache = defaultdict[NormalizedName, dict[Version, list[Link]]]


logger = logging.getLogger(__name__)


def make_absolute_url(url: str, base_url: str) -> str:
    """Makes a URL absolute by joining it with a base URL
    if it is not already absolute.
    """
    # This shortcut covers the absolute URL schemes commonly emitted by simple
    # repository pages. Other absolute forms still go through urljoin, which
    # preserves correct handling for protocol-relative URLs and uncommon schemes.
    if url.startswith(("http://", "https://", "file://")):
        return url
    return urllib.parse.urljoin(base_url, url)


class LinkSource:
    VERSION_REGEX = re.compile(r"(?i)([a-z0-9_\-.]+?)-(?=\d)([a-z0-9_.!+-]+)")
    CLEAN_REGEX = re.compile(r"[^a-z0-9$&+,/:;=?@.#%_\\|-]", re.IGNORECASE)
    SUPPORTED_FORMATS: ClassVar[list[str]] = [
        ".tar.gz",
        ".whl",
        ".zip",
        ".tar.bz2",
        ".tar.xz",
        ".tar.Z",
        ".tar",
    ]

    def __init__(self, url: str) -> None:
        self._url = url
        self.__link_cache: LinkCache = defaultdict(dict)

    @property
    def url(self) -> str:
        return self._url

    def versions(self, name: NormalizedName) -> Iterator[Version]:
        yield from self._link_factory_cache[name]

    @property
    def packages(self) -> Iterator[Package]:
        for link in self.links:
            pkg = self.link_package_data(link)

            if pkg:
                yield pkg

    @property
    def links(self) -> Iterator[Link]:
        for name, versions in self._link_factory_cache.items():
            for version in versions:
                yield from self.links_for_version(name, version)

    @classmethod
    def _link_package_name_and_version(
        cls, filename: str
    ) -> tuple[NormalizedName, Version] | None:
        """Extract just the (normalized name, version) from a filename.

        This is the hot path used when building the link cache: it works on the
        filename alone so that the cache can be populated without constructing a
        `Link` (let alone a full `Package`) for every file. The `Link` for a
        given file is only built when its version is actually retrieved.
        """
        name: str | None = None
        version_string: str | None = None
        m = wheel_file_re.match(filename) or sdist_file_re.match(filename)

        if m:
            name = m.group("name")
            version_string = m.group("ver")
        else:
            info, _ext = splitext(filename, is_filename=True)
            match = cls.VERSION_REGEX.match(info)
            if match:
                name = match.group(1)
                version_string = match.group(2)

        if not (name and version_string):
            return None

        try:
            version = Version.parse(version_string)
        except InvalidVersionError:
            logger.debug(
                "Skipping file (%s) due to invalid version (%s)",
                filename,
                version_string,
            )
            return None

        return canonicalize_name(name), version

    @classmethod
    def link_package_data(cls, link: Link) -> Package | None:
        name_and_version = cls._link_package_name_and_version(link.filename)
        if name_and_version is None:
            return None

        name, version = name_and_version
        return Package(name, version, source_url=link.url)

    def links_for_version(
        self, name: NormalizedName, version: Version
    ) -> Iterator[Link]:
        if links := self.__link_cache[name].get(version):
            yield from links
        else:
            self.__link_cache[name][version] = [
                make_link() for make_link in self._link_factory_cache[name][version]
            ]
            yield from self.__link_cache[name][version]

    def clean_link(self, url: str) -> str:
        """Makes sure a link is fully encoded.  That is, if a ' ' shows up in
        the link, it will be rewritten to %20 (while not over-quoting
        % or other characters)."""
        return self.CLEAN_REGEX.sub(lambda match: f"%{ord(match.group(0)):02x}", url)

    def yanked(self, name: NormalizedName, version: Version) -> str | bool:
        reasons = set()
        for link in self.links_for_version(name, version):
            if link.yanked:
                if link.yanked_reason:
                    reasons.add(link.yanked_reason)
            else:
                # release is not yanked if at least one file is not yanked
                return False
        # if all files are yanked (or there are no files) the release is yanked
        if reasons:
            return "\n".join(sorted(reasons))
        return True

    @cached_property
    def _link_factory_cache(self) -> LinkFactoryCache:
        """ATTENTION:
        The factories should only be called in links_for_version
        so that the __link_cache, which avoids calling the same factory twice,
        is populated.
        """
        raise NotImplementedError


class SimpleRepositoryRootPage:
    """
    This class represents the parsed content of a "simple" repository's root page.
    """

    def search(self, query: str | list[str]) -> list[str]:
        tokens = [query] if isinstance(query, str) else query
        # Compare in canonicalized form so that names differing only in case
        # or separator match (e.g. "django" should match a project listed as
        # "Django", and "My_Package" should match "my-package"), while still
        # returning the names as listed by the repository.
        normalized_tokens = [canonicalize_name(token) for token in tokens]

        # A repository may list the same project under names that differ
        # only in case or separator (e.g. "Django" and "django"); return
        # only the first such listing so results are not duplicated.
        seen: set[str] = set()
        matches: list[str] = []
        for name in self.package_names:
            canonical_name = canonicalize_name(name)
            if canonical_name in seen:
                continue
            if any(token in canonical_name for token in normalized_tokens):
                seen.add(canonical_name)
                matches.append(name)

        return matches

    @cached_property
    def package_names(self) -> list[str]:
        # should be overridden in subclasses
        return []
