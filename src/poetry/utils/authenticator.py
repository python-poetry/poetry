from __future__ import annotations

import dataclasses
import functools
import logging
import time
import urllib.parse

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import requests
import requests.adapters
import requests.auth
import requests.exceptions

from cachecontrol import CacheControlAdapter
from cachecontrol.caches import SeparateBodyFileCache
from requests_toolbelt import user_agent

from poetry.__version__ import __version__
from poetry.config.config import Config
from poetry.console.exceptions import ConsoleMessage
from poetry.console.exceptions import PoetryRuntimeError
from poetry.exceptions import PoetryError
from poetry.utils.constants import REQUESTS_TIMEOUT
from poetry.utils.constants import RETRY_AFTER_HEADER
from poetry.utils.constants import STATUS_FORCELIST
from poetry.utils.password_manager import HTTPAuthCredential
from poetry.utils.password_manager import PasswordManager
from poetry.utils.threading import atomic_cached_property


if TYPE_CHECKING:
    from datetime import datetime

    from cleo.io.io import IO


logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class RepositoryCertificateConfig:
    cert: Path | None = dataclasses.field(default=None)
    client_cert: Path | None = dataclasses.field(default=None)
    verify: bool = dataclasses.field(default=True)

    @classmethod
    def create(
        cls, repository: str, config: Config | None
    ) -> RepositoryCertificateConfig:
        config = config if config else Config.create()

        verify: str | bool = config.get(
            ["certificates", repository, "verify"],
            config.get(["certificates", repository, "cert"], True),
        )
        client_cert: str = config.get(["certificates", repository, "client-cert"])

        return cls(
            cert=Path(verify) if isinstance(verify, str) else None,
            client_cert=Path(client_cert) if client_cert else None,
            verify=verify if isinstance(verify, bool) else True,
        )


@dataclasses.dataclass
class AuthenticatorRepositoryConfig:
    name: str
    url: str
    scheme: str = dataclasses.field(init=False)
    netloc: str = dataclasses.field(init=False)
    path: str = dataclasses.field(init=False)
    _path_segments: list[str] = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        parsed_url = urllib.parse.urlsplit(self.url)
        self.scheme = parsed_url.scheme
        self.netloc = parsed_url.netloc
        self.path = parsed_url.path
        self._path_segments = _path_segments(self.path)

    def path_match_key(self, path: str) -> tuple[int, bool]:
        """
        Rank how well a request path matches this repository's path.

        The key is the number of leading segments shared with the request
        and whether the request lies within the repository path
        (i.e. all repository segments are shared).
        Higher keys are better matches.
        """
        segments = _path_segments(path)
        shared = 0
        for own, other in zip(self._path_segments, segments):
            if own != other:
                break
            shared += 1

        return shared, shared == len(self._path_segments)

    def certs(self, config: Config) -> RepositoryCertificateConfig:
        return RepositoryCertificateConfig.create(self.name, config)

    def get_http_credentials(
        self, password_manager: PasswordManager
    ) -> HTTPAuthCredential:
        # try with the repository name via the password manager
        credential = password_manager.get_http_auth(self.name)

        if credential.password is not None:
            return credential

        if password_manager.use_keyring:
            # fallback to url and netloc based keyring entries
            credential = password_manager.get_credential(
                self.url, self.netloc, username=credential.username
            )

        return credential


class AtomicSeparateBodyFileCache(SeparateBodyFileCache):
    """
    Cache that only publishes an entry once its body is readable.

    A cache entry consists of a metadata file and a separate body file, and the
    controller writes the metadata first. A concurrent lookup in between the two
    writes finds the metadata without the body, which deserializes into a
    response with an empty body. For a package index that means "this package
    has no releases", so a parallel install concludes that a dependency does not
    exist.

    Writing the body before the metadata closes the window, so an entry only
    becomes readable once it is complete. Metadata that is still in flight, or
    that an interrupted write left behind, counts as a miss instead of an empty
    response.
    """

    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        # Metadata of entries whose body has not been written yet. Held back so
        # that the metadata file appears only after its body file.
        self._pending_metadata: dict[str, bytes] = {}

    def set(
        self, key: str, value: bytes, expires: int | datetime | None = None
    ) -> None:
        if self._body_path(key).exists():
            # An entry for this key is already stored in full. This happens when
            # a revalidation only refreshes the headers of the cached response,
            # and it must not be held back: no body follows, so nothing would
            # ever publish it.
            super().set(key, value, expires)
            return

        self._pending_metadata[key] = value

    def set_body(self, key: str, body: bytes) -> None:
        super().set_body(key, body)

        metadata = self._pending_metadata.pop(key, None)
        if metadata is not None:
            super().set(key, metadata)

    def get(self, key: str) -> bytes | None:
        # Metadata without a body belongs to an entry that is still being
        # published or to a write that was interrupted. Neither can be served,
        # so report a miss and let the caller fetch the entry again.
        if not self._body_path(key).exists():
            return None
        return super().get(key)

    def delete(self, key: str) -> None:
        self._pending_metadata.pop(key, None)
        super().delete(key)

    def _body_path(self, key: str) -> Path:
        return Path(self._fn(key) + ".body")


class Authenticator:
    def __init__(
        self,
        config: Config | None = None,
        io: IO | None = None,
        cache_id: str | None = None,
        disable_cache: bool = False,
        pool_size: int = requests.adapters.DEFAULT_POOLSIZE,
    ) -> None:
        self._config = config or Config.create()
        self._io = io
        self._sessions_for_netloc: dict[str, requests.Session] = {}
        self._credentials: dict[str, HTTPAuthCredential] = {}
        self._certs: dict[str, RepositoryCertificateConfig] = {}
        self._password_manager = PasswordManager(self._config)

        # Poetry < 2.4: FileCache -> directory "_http"
        # Poetry >= 2.4: SeparateBodyCache -> directory "_http_"
        # See https://github.com/python-poetry/poetry/pull/10816 for details.
        self._cache_control = (
            AtomicSeparateBodyFileCache(
                self._config.repository_cache_directory
                / (cache_id or "_default_cache")
                / "_http_"
            )
            if not disable_cache
            else None
        )

        self.get_repository_config_for_url = functools.lru_cache(maxsize=None)(
            self._get_repository_config_for_url
        )
        self._pool_size = pool_size
        self._user_agent = user_agent("poetry", __version__)

    def create_session(self) -> requests.Session:
        session = requests.Session()
        session.headers["User-Agent"] = self._user_agent

        if self._cache_control is None:
            return session

        adapter = CacheControlAdapter(
            cache=self._cache_control,
            pool_maxsize=self._pool_size,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        return session

    def get_session(self, url: str | None = None) -> requests.Session:
        if not url:
            return self.create_session()

        parsed_url = urllib.parse.urlsplit(url)
        netloc = parsed_url.netloc

        if netloc not in self._sessions_for_netloc:
            logger.debug("Creating new session for %s", netloc)
            self._sessions_for_netloc[netloc] = self.create_session()

        return self._sessions_for_netloc[netloc]

    def close(self) -> None:
        for session in self._sessions_for_netloc.values():
            if session is not None:
                session.close()

    def __del__(self) -> None:
        self.close()

    def delete_cache(self, url: str) -> None:
        if self._cache_control is not None:
            self._cache_control.delete(key=url)

    def authenticated_url(self, url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        credential = self.get_credentials_for_url(url)

        if credential.username is not None and credential.password is not None:
            username = urllib.parse.quote(credential.username, safe="")
            password = urllib.parse.quote(credential.password, safe="")

            return (
                f"{parsed.scheme}://{username}:{password}@{parsed.netloc}{parsed.path}"
            )

        return url

    def request(
        self, method: str, url: str, raise_for_status: bool = True, **kwargs: Any
    ) -> requests.Response:
        headers = kwargs.get("headers")
        credential = self.get_credentials_for_url(url)

        auth = None
        if credential.username is not None or credential.password is not None:
            auth = requests.auth.HTTPBasicAuth(
                credential.username or "", credential.password or ""
            )

        request = requests.Request(method, url, headers=headers, auth=auth)

        session = self.get_session(url=url)
        prepared_request = session.prepare_request(request)

        proxies: dict[str, str] = kwargs.get("proxies", {})
        stream: bool | None = kwargs.get("stream")

        certs = self.get_certs_for_url(url)
        verify: bool | str | Path | None = kwargs.get("verify")
        if verify is None:
            verify = certs.cert or certs.verify
        cert: str | Path | None = kwargs.get("cert") or certs.client_cert

        if cert is not None:
            cert = str(cert)

        verify = str(verify) if isinstance(verify, Path) else verify

        settings = session.merge_environment_settings(
            prepared_request.url, proxies, stream, verify, cert
        )

        timeout = kwargs.get("timeout", REQUESTS_TIMEOUT)
        allow_redirects = kwargs.get("allow_redirects", True)

        attempt = 0
        resp = None

        while True:
            is_last_attempt = attempt >= 5
            try:
                # Send the request.
                resp = session.send(
                    prepared_request,
                    timeout=timeout,
                    allow_redirects=allow_redirects,
                    **settings,
                )
            except (requests.exceptions.ConnectionError, OSError) as e:
                if is_last_attempt:
                    parsed_url = urllib.parse.urlsplit(url)
                    exc = PoetryRuntimeError.create(
                        reason=f"<error>All attempts to connect to <c1>{parsed_url.netloc}</> failed.</>",
                        exception=e,
                    )
                    exc.append(
                        ConsoleMessage(
                            "the server is not responding to requests at the moment\n"
                            "the hostname cannot be resolved by your DNS\n"
                            "your network is not connected to the internet\n"
                        )
                        .indent("    - ")
                        .make_section("Probable Causes")
                        .wrap("warning")
                    )
                    exc.append(
                        ConsoleMessage(
                            f"<b>Note:</> The path requested was <c1>{parsed_url.path}</>.",
                            debug=True,
                        )
                    )
                    raise exc
            else:
                if resp.status_code not in STATUS_FORCELIST or is_last_attempt:
                    if raise_for_status:
                        resp.raise_for_status()
                    return resp

            if not is_last_attempt:
                attempt += 1
                delay = self._get_backoff(resp, attempt)
                logger.debug("Retrying HTTP request in %s seconds.", delay)
                time.sleep(delay)
                continue

        # this should never really be hit under any sane circumstance
        raise PoetryError(f"Failed HTTP request: {method.upper()} {url}")

    def _get_backoff(self, response: requests.Response | None, attempt: int) -> float:
        if response is not None:
            retry_after = response.headers.get(RETRY_AFTER_HEADER, "")
            if retry_after:
                return float(retry_after)

        return 0.5 * attempt

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("get", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("allow_redirects", False)
        return self.request("head", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("post", url, **kwargs)

    def _get_credentials_for_repository(
        self, repository: AuthenticatorRepositoryConfig
    ) -> HTTPAuthCredential:
        # cache repository credentials by repository url to avoid multiple keyring
        # backend queries when packages are being downloaded from the same source
        key = repository.url

        if key not in self._credentials:
            self._credentials[key] = repository.get_http_credentials(
                password_manager=self._password_manager
            )

        return self._credentials[key]

    def _get_credentials_for_url(
        self, url: str, exact_match: bool = False
    ) -> HTTPAuthCredential:
        repository = self.get_repository_config_for_url(url, exact_match)

        if repository is not None:
            # _get_credentials_for_repository() already consults the password manager
            # - by repository name, and (as a keyring fallback) by the repository url
            # and netloc. Asking the password manager again here would only add
            # a keyring lookup for the full request url, which is never a meaningful
            # service name, while repeating the netloc lookup that was just performed.
            return self._get_credentials_for_repository(repository=repository)

        # No configured repository matches: fall back to a keyring lookup by
        # the request url and netloc.
        parsed_url = urllib.parse.urlsplit(url)
        credential = self._password_manager.get_credential(url, parsed_url.netloc)

        return HTTPAuthCredential(
            username=credential.username, password=credential.password
        )

    def get_credentials_for_git_url(self, url: str) -> HTTPAuthCredential:
        parsed_url = urllib.parse.urlsplit(url)

        if parsed_url.scheme not in {"http", "https"}:
            return HTTPAuthCredential()

        key = f"git+{url}"

        if key not in self._credentials:
            self._credentials[key] = self._get_credentials_for_url(url, True)

        return self._credentials[key]

    def get_credentials_for_url(self, url: str) -> HTTPAuthCredential:
        parsed_url = urllib.parse.urlsplit(url)
        netloc = parsed_url.netloc

        if url not in self._credentials:
            if "@" not in netloc:
                # no credentials were provided in the url, try finding the
                # best repository configuration
                self._credentials[url] = self._get_credentials_for_url(url)
            else:
                # Split from the right because that's how urllib.parse.urlsplit()
                # behaves if more than one @ is present (which can be checked using
                # the password attribute of urlsplit()'s return value).
                auth, netloc = netloc.rsplit("@", 1)
                # Split from the left because that's how urllib.parse.urlsplit()
                # behaves if more than one : is present (which again can be checked
                # using the password attribute of the return value)
                user, password = auth.split(":", 1) if ":" in auth else (auth, "")
                self._credentials[url] = HTTPAuthCredential(
                    urllib.parse.unquote(user),
                    urllib.parse.unquote(password),
                )

        return self._credentials[url]

    def get_pypi_token(self, name: str) -> str | None:
        return self._password_manager.get_pypi_token(name)

    def get_http_auth(self, name: str) -> HTTPAuthCredential | None:
        if name == "pypi":
            repository = AuthenticatorRepositoryConfig(
                name, "https://upload.pypi.org/legacy/"
            )
        else:
            if name not in self.configured_repositories:
                return None
            repository = self.configured_repositories[name]

        return self._get_credentials_for_repository(repository=repository)

    def get_certs_for_repository(self, name: str) -> RepositoryCertificateConfig:
        if name.lower() == "pypi" or name not in self.configured_repositories:
            return RepositoryCertificateConfig()
        return self.configured_repositories[name].certs(self._config)

    @atomic_cached_property
    def configured_repositories(self) -> dict[str, AuthenticatorRepositoryConfig]:
        repositories = {}
        for repository_name in self._config.get("repositories", []):
            url = self._config.get(["repositories", repository_name, "url"])
            if not url:
                raise PoetryError(
                    f"The repository {repository_name!r} is missing a url. "
                    f"Please set it with `poetry config repositories.{repository_name} <url>`."
                )
            repositories[repository_name] = AuthenticatorRepositoryConfig(
                repository_name, url
            )

        return repositories

    def reset_credentials_cache(self) -> None:
        self.get_repository_config_for_url.cache_clear()
        self._credentials = {}

    def add_repository(self, name: str, url: str) -> None:
        self.configured_repositories[name] = AuthenticatorRepositoryConfig(name, url)
        self.reset_credentials_cache()

    def get_certs_for_url(self, url: str) -> RepositoryCertificateConfig:
        if url not in self._certs:
            self._certs[url] = self._get_certs_for_url(url)
        return self._certs[url]

    def _get_repository_config_for_url(
        self, url: str, exact_match: bool = False
    ) -> AuthenticatorRepositoryConfig | None:
        parsed_url = urllib.parse.urlsplit(url)
        candidates = []

        for repository in self.configured_repositories.values():
            if repository.scheme == "https" and parsed_url.scheme != "https":
                # never send credentials configured for https in the clear
                continue

            if exact_match:
                if (
                    parsed_url.netloc == repository.netloc
                    and parsed_url.path == repository.path
                ):
                    return repository
                continue

            # Credentials are scoped to the host: PEP 503 places no constraints on
            # where an index hosts its files, so every repository on the same
            # netloc is a candidate.
            if repository.netloc == parsed_url.netloc:
                candidates.append(repository)

        if not candidates:
            return None

        if len(candidates) > 1:
            logger.debug(
                "Multiple source configurations found for %s - %s",
                parsed_url.netloc,
                ", ".join(c.name for c in candidates),
            )
            # Prefer the repository sharing the most whole path segments with the
            # request; among equals, one whose path contains the request. The sort
            # is stable, so remaining ties keep the configuration order.
            candidates.sort(
                key=lambda c: c.path_match_key(parsed_url.path), reverse=True
            )

        return candidates[0]

    def _get_certs_for_url(self, url: str) -> RepositoryCertificateConfig:
        selected = self.get_repository_config_for_url(url)
        if selected:
            return selected.certs(config=self._config)
        return RepositoryCertificateConfig()


def _path_segments(path: str) -> list[str]:
    return [segment for segment in path.split("/") if segment]


_authenticator: Authenticator | None = None


def get_default_authenticator() -> Authenticator:
    global _authenticator

    if _authenticator is None:
        _authenticator = Authenticator()

    return _authenticator
