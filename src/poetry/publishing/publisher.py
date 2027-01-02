from __future__ import annotations

import logging

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from poetry.exceptions import PoetryError
from poetry.publishing.uploader import Uploader
from poetry.utils.authenticator import Authenticator
from poetry.utils.authenticator import RepositoryCertificateConfig


if TYPE_CHECKING:
    from pathlib import Path
    from urllib.parse import SplitResult

    from cleo.io.io import IO

    from poetry.poetry import Poetry

logger = logging.getLogger(__name__)


def _normalize_legacy_repository_url(url: str) -> str:
    if url.endswith("/legacy"):
        url += "/"
    return url


def _parse_repository_url(url: str) -> SplitResult:
    try:
        parsed = urlsplit(url)
        # urlsplit only validates the port when it is accessed.
        _ = parsed.port
    except ValueError as e:
        raise PoetryError("Invalid repository URL.") from e
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or any(c.isspace() for c in parsed.netloc)
    ):
        raise PoetryError("Expected an HTTP or HTTPS repository URL with a host.")
    if parsed.username is not None:
        raise PoetryError(
            "Use --username and --password instead of credentials in the repository URL."
        )
    return parsed


class Publisher:
    """
    Registers and publishes packages to remote repositories.
    """

    def __init__(self, poetry: Poetry, io: IO, dist_dir: Path | None = None) -> None:
        self._poetry = poetry
        self._package = poetry.package
        self._io = io
        self._uploader = Uploader(poetry, io, dist_dir)
        self._authenticator = Authenticator(poetry.config, self._io)

    @property
    def files(self) -> list[Path]:
        return self._uploader.files

    def publish(
        self,
        repository_name: str | None,
        username: str | None,
        password: str | None,
        cert: Path | None = None,
        client_cert: Path | None = None,
        dry_run: bool = False,
        skip_existing: bool = False,
    ) -> None:
        direct_url = (
            repository_name is not None
            and "://" in repository_name
            and self._poetry.config.get(["repositories", repository_name]) is None
        )
        if not repository_name:
            url = "https://upload.pypi.org/legacy/"
            repository_name = "pypi"
        elif direct_url:
            parsed = _parse_repository_url(repository_name)
            url = parsed._replace(
                path=_normalize_legacy_repository_url(parsed.path)
            ).geturl()
            repository_name = parsed.netloc
        else:
            # Retrieving config information
            url = self._poetry.config.get(["repositories", repository_name, "url"])
            if not url:
                if repository_name in self._poetry.config.get("repositories", {}):
                    reason = "is missing a url"
                else:
                    reason = "is not defined"
                raise PoetryError(
                    f"The repository {repository_name!r} {reason}. Please set it with "
                    f"`poetry config repositories.{repository_name} <url>`."
                )
            url = _normalize_legacy_repository_url(url)

        if not direct_url and not (username and password):
            # Check if we have a token first
            token = self._authenticator.get_pypi_token(repository_name)
            if token:
                logger.debug("Found an API token for %s.", repository_name)
                username = "__token__"
                password = token
            else:
                auth = self._authenticator.get_http_auth(repository_name)
                if auth:
                    logger.debug(
                        "Found authentication information for %s.", repository_name
                    )
                    username = auth.username
                    password = auth.password

        certificates = (
            RepositoryCertificateConfig()
            if direct_url
            else self._authenticator.get_certs_for_repository(repository_name)
        )
        resolved_cert = cert or certificates.cert or certificates.verify
        resolved_client_cert = client_cert or certificates.client_cert

        self._uploader.auth(username, password)

        if not direct_url and repository_name == "pypi":
            repository_name = "PyPI"
        self._io.write_line(
            f"Publishing <c1>{self._package.pretty_name}</c1>"
            f" (<c2>{self._uploader.version}</c2>) to"
            f" <info>{repository_name}</info>"
        )

        self._uploader.upload(
            url,
            cert=resolved_cert,
            client_cert=resolved_client_cert,
            dry_run=dry_run,
            skip_existing=skip_existing,
        )
