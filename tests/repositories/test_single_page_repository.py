from __future__ import annotations

import re

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest

from packaging.utils import canonicalize_name
from poetry.core.constraints.version import Version
from poetry.core.packages.dependency import Dependency

from poetry.repositories.cached_repository import CachedRepository
from poetry.repositories.exceptions import PackageNotFoundError
from poetry.repositories.legacy_repository import LegacyRepository
from poetry.repositories.link_sources.html import HTMLPage
from poetry.repositories.single_page_repository import SinglePageRepository


if TYPE_CHECKING:
    import responses

    from packaging.utils import NormalizedName

    from poetry.config.config import Config


class MockSinglePageRepository(SinglePageRepository):
    FIXTURES = Path(__file__).parent / "fixtures" / "single-page"

    def __init__(self, page: str) -> None:
        super().__init__(
            "single-page",
            url=f"http://single-page.foo.bar/single/page/repo/{page}.html",
            disable_cache=True,
        )
        self._lazy_wheel = False

    def _get_page(self, name: NormalizedName) -> HTMLPage:
        fixture = self.FIXTURES / self.url.rsplit("/", 1)[-1]
        if not fixture.exists():
            raise PackageNotFoundError(f"Package [{name}] not found.")

        with fixture.open(encoding="utf-8") as f:
            return HTMLPage(self._url, f.read())

    def _download(
        self, url: str, dest: Path, *, raise_accepts_ranges: bool = False
    ) -> None:
        raise RuntimeError("Tests are not configured for downloads")


def test_single_page_repository_get_page() -> None:
    repo = MockSinglePageRepository("jax_releases")

    page = repo.get_page("/ignored")
    links = list(page.links)

    assert len(links) == 21

    for link in links:
        assert re.match(r"^(jax|jaxlib)-0\.3\.\d.*\.(whl|tar\.gz)$", link.filename)
        assert link.netloc == "storage.googleapis.com"
        assert link.path.startswith("/jax-releases/")


def test_single_page_repository_find_packages() -> None:
    repo = MockSinglePageRepository("jax_releases")

    dep = Dependency("jaxlib", "0.3.7")

    packages = repo.find_packages(dep)

    assert len(packages) == 1

    package = packages[0]
    assert package.name == dep.name
    assert package.to_dependency().to_pep_508() == dep.to_pep_508()


def test_single_page_repository_get_page_with_relative_links() -> None:
    repo = MockSinglePageRepository("mmcv_torch_releases")

    base_path = Path("/single/page/torch1.12.0")
    page = repo.get_page("mmcv")
    for link in page.links:
        path = Path(link.path)
        assert path.parent == base_path


def test_get_page_fetches_repository_url(http: responses.RequestsMock) -> None:
    url = "https://single-page.example.org/packages.html"
    http.get(url, body='<a href="demo-1.2.3.tar.gz">demo</a>')
    repo = SinglePageRepository("single-page", url=url, disable_cache=True)

    page = repo.get_page("ignored")

    assert [link.filename for link in page.links] == ["demo-1.2.3.tar.gz"]


def test_get_page_raises_if_repository_is_missing(
    http: responses.RequestsMock,
) -> None:
    url = "https://single-page.example.org/packages.html"
    http.get(url, status=404)
    repo = SinglePageRepository("single-page", url=url, disable_cache=True)

    with pytest.raises(PackageNotFoundError, match=r"Package \[demo\] not found\."):
        repo.get_page("demo")


def test_cache_is_not_shared_with_legacy_repository(config: Config) -> None:
    url = "https://single-page.example.org/packages.html"
    legacy = LegacyRepository("demo", url=url, config=config)
    single_page = SinglePageRepository("demo", url=url, config=config)

    assert legacy._cache_dir != single_page._cache_dir

    name = canonicalize_name("demo")
    version = Version.parse("1.2.3")
    legacy._release_cache.put(
        f"{name}:{version}",
        {
            "_cache_version": str(CachedRepository.CACHE_VERSION),
            "name": "demo",
            "version": "1.2.3",
            "summary": "cached by the legacy repository",
            "requires_dist": [],
            "requires_python": ">=3.9",
            "files": [],
        },
    )

    def _get_release_info(name: NormalizedName, version: Version) -> dict[str, Any]:
        return {
            "_cache_version": str(CachedRepository.CACHE_VERSION),
            "name": "demo",
            "version": "1.2.3",
            "summary": "fetched by the single page repository",
            "requires_dist": [],
            "requires_python": ">=3.9",
            "files": [],
        }

    single_page._get_release_info = _get_release_info  # type: ignore[method-assign]

    assert (
        single_page.get_release_info(name, version).summary
        == "fetched by the single page repository"
    )
