from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re

from pathlib import Path
from subprocess import CalledProcessError
from typing import TYPE_CHECKING
from urllib.parse import urljoin
from urllib.parse import urlparse
from urllib.parse import urlunparse

from dulwich import porcelain
from dulwich.client import HTTPUnauthorized
from dulwich.client import get_transport_and_path
from dulwich.config import ConfigFile
from dulwich.config import parse_submodules
from dulwich.errors import NotGitRepository
from dulwich.file import FileLocked
from dulwich.index import IndexEntry
from dulwich.object_store import peel_sha
from dulwich.objects import S_ISGITLINK
from dulwich.objects import ObjectID
from dulwich.protocol import PEELED_TAG_SUFFIX
from dulwich.refs import Ref
from dulwich.repo import Repo

from poetry.console.exceptions import PoetryRuntimeError
from poetry.utils.authenticator import get_default_authenticator
from poetry.utils.helpers import remove_directory


if TYPE_CHECKING:
    from collections.abc import Mapping

    from dulwich.client import FetchPackResult
    from dulwich.client import GitClient


logger = logging.getLogger(__name__)

# A relative URL by definition starts with ../ or ./
RELATIVE_SUBMODULE_REGEX = re.compile(r"^\.{1,2}/")

# Common error messages
ERROR_MESSAGE_NOTE = (
    "<b>Note:</> This error arises from interacting with "
    "the specified vcs source and is likely not a "
    "Poetry issue."
)
ERROR_MESSAGE_PROBLEMS_SECTION_START = (
    "This issue could be caused by any of the following;\n"
)
ERROR_MESSAGE_PROBLEMS_SECTION_START_NETWORK_ISSUES = (
    f"{ERROR_MESSAGE_PROBLEMS_SECTION_START}\n"
    "- there are network issues in this environment"
)
ERROR_MESSAGE_BAD_REVISION = (
    "- the revision ({revision}) you have specified\n"
    "    - was misspelled\n"
    "    - is invalid (must be a sha or symref)\n"
    "    - is not present on remote"
)
ERROR_MESSAGE_BAD_REMOTE = (
    "- the remote ({remote}) you have specified\n"
    "    - was misspelled\n"
    "    - does not exist\n"
    "    - requires credentials that were either not configured or are incorrect\n"
    "    - contains Git submodules that require credentials that were either not configured or are incorrect\n"
    "    - is inaccessible due to network issues"
)
ERROR_MESSAGE_FILE_LOCK = (
    "- another process is holding the file lock\n"
    "- another process crashed while holding the file lock\n\n"
    "Try again later or remove the {lock_file} manually"
    " if you are sure no other process is holding it."
)


def is_revision_sha(revision: str | None) -> bool:
    return re.match(r"^\b[0-9a-f]{5,40}\b$", revision or "") is not None


def peeled_tag(ref: str | bytes) -> Ref:
    if isinstance(ref, str):
        ref = ref.encode("utf-8")
    return Ref(ref + PEELED_TAG_SUFFIX)


@dataclasses.dataclass
class GitRefSpec:
    branch: str | None = None
    revision: str | None = None
    tag: str | None = None
    ref: Ref = dataclasses.field(default_factory=lambda: Ref(b"HEAD"))

    def resolve(self, remote_refs: FetchPackResult, repo: Repo) -> None:
        """
        Resolve the ref using the provided remote refs.
        """
        self._normalise(remote_refs=remote_refs, repo=repo)
        self._set_head(remote_refs=remote_refs, repo=repo)

    def _normalise(self, remote_refs: FetchPackResult, repo: Repo) -> None:
        """
        Internal helper method to determine if given revision is
            1. a full sha; if so, use it as is.
            2. a branch or tag; if so, set corresponding properties.
            3. a short sha; if so, resolve full sha and set as revision
        """
        if self.revision and self.is_sha_full:
            # a full sha identifies the commit itself, even if the remote
            # has a tag or branch with the same name; git accepts it in
            # upper case as well, dulwich only in lower case
            self.revision = self.revision.lower()
            return

        if self.revision:
            ref = f"refs/tags/{self.revision}".encode()
            if ref in remote_refs.refs or peeled_tag(ref) in remote_refs.refs:
                # this is a tag, incorrectly specified as a revision, tags take priority
                self.tag = self.revision
                self.revision = None
            elif (
                self.revision.encode("utf-8") in remote_refs.refs
                or f"refs/heads/{self.revision}".encode() in remote_refs.refs
            ):
                # this is most likely a ref spec or a branch incorrectly specified
                self.branch = self.revision
                self.revision = None
        elif (
            self.branch
            and f"refs/heads/{self.branch}".encode() not in remote_refs.refs
            and (
                f"refs/tags/{self.branch}".encode() in remote_refs.refs
                or peeled_tag(f"refs/tags/{self.branch}") in remote_refs.refs
            )
        ):
            # this is a tag incorrectly specified as a branch
            self.tag = self.branch
            self.branch = None

        if self.revision and self.is_sha_short:
            # revision is a short sha, resolve to full sha
            # (only branches and tags have been fetched, see Git._clone)
            matches = [
                sha.decode("utf-8")
                for sha in repo.object_store.iter_prefix(self.revision.encode("utf-8"))
                if repo.object_store[sha].type_name not in {b"blob", b"tree"}
            ]
            if len(matches) > 1:
                raise PoetryRuntimeError.create(
                    reason=(
                        f"<error>The abbreviated revision '{self.revision}' is"
                        " ambiguous, use the full commit hash instead.</>"
                    ),
                    info=["Matching revisions:\n- " + "\n- ".join(sorted(matches))],
                )
            if matches:
                self.revision = matches[0]

    def _set_head(self, remote_refs: FetchPackResult, repo: Repo) -> None:
        """
        Internal helper method to populate ref and set its SHA as the remote's head
        and default ref.
        """
        self.ref = remote_refs.symrefs[Ref(b"HEAD")]

        head: ObjectID | None
        if self.revision:
            head = ObjectID(self.revision.encode("utf-8"))
        else:
            if self.tag:
                ref = Ref(f"refs/tags/{self.tag}".encode())
                peeled = peeled_tag(ref)
                self.ref = peeled if peeled in remote_refs.refs else ref
            elif self.branch:
                self.ref = (
                    Ref(self.branch.encode("utf-8"))
                    if self.is_ref
                    else Ref(f"refs/heads/{self.branch}".encode())
                )
            head = remote_refs.refs[self.ref]

            # Peel tag objects to get the underlying commit SHA.
            # Annotated tags are Tag objects, not Commit objects. Operations like
            # reset_index() expect HEAD to point to a Commit, so we must peel tags
            # to extract the commit SHA they reference.
            # Object not in store yet will be handled during fetch
            if head is not None:
                with contextlib.suppress(KeyError):
                    head = peel_sha(repo.object_store, head)[1].id

        remote_refs.refs[self.ref] = remote_refs.refs[Ref(b"HEAD")] = head

    @property
    def key(self) -> str:
        return self.revision or self.branch or self.tag or self.ref.decode("utf-8")

    @property
    def is_sha(self) -> bool:
        return is_revision_sha(revision=self.revision)

    @property
    def is_ref(self) -> bool:
        return self.branch is not None and (
            self.branch.startswith("refs/") or self.branch == "HEAD"
        )

    @property
    def is_sha_short(self) -> bool:
        return self.revision is not None and self.is_sha and len(self.revision) < 40

    @property
    def is_sha_full(self) -> bool:
        # object ids have 40 hex characters (SHA-1) or 64 (SHA-256),
        # in lower or upper case
        return (
            self.revision is not None
            and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", self.revision)
            is not None
        )


@dataclasses.dataclass
class GitRepoLocalInfo:
    repo: dataclasses.InitVar[Repo | Path]
    origin: str = dataclasses.field(init=False)
    revision: str = dataclasses.field(init=False)

    def __post_init__(self, repo: Repo | Path) -> None:
        repo = Git.as_repo(repo=repo) if not isinstance(repo, Repo) else repo
        self.origin = Git.get_remote_url(repo=repo, remote="origin")
        self.revision = Git.get_revision(repo=repo)


class Git:
    @staticmethod
    def as_repo(repo: Path) -> Repo:
        return Repo(str(repo))

    @staticmethod
    def get_remote_url(repo: Repo, remote: str = "origin") -> str:
        with repo:
            config = repo.get_config()
            section = (b"remote", remote.encode("utf-8"))

            url = ""
            if config.has_section(section):
                value = config.get(section, b"url")
                url = value.decode("utf-8")

            return url

    @staticmethod
    def get_revision(repo: Repo) -> str:
        with repo:
            return repo.get_peeled(Ref(b"HEAD")).decode("utf-8")

    @classmethod
    def info(cls, repo: Repo | Path) -> GitRepoLocalInfo:
        return GitRepoLocalInfo(repo=repo)

    @staticmethod
    def get_name_from_source_url(url: str) -> str:
        # like git, use the name of the parent directory for "path/to/repo/.git"
        url = url.rstrip("/").removesuffix("/.git").rstrip("/")
        return url.rsplit("/", 1)[-1].removesuffix(".git")

    @classmethod
    def _fetch_remote_refs(
        cls, url: str, local: Repo, *, only_branches_and_tags: bool = False
    ) -> FetchPackResult:
        """
        Helper method to fetch remote refs.

        If `only_branches_and_tags` is set, the objects of other refs are not fetched.
        """
        client: GitClient
        path: str

        credentials = get_default_authenticator().get_credentials_for_git_url(url=url)

        username = None
        password = None
        if credentials.password and credentials.username:
            # we do this conditionally as otherwise, dulwich might complain if these
            # parameters are passed in for an ssh url
            username = credentials.username
            password = credentials.password

        config = local.get_config_stack()
        client, path = get_transport_and_path(
            url, config=config, username=username, password=password
        )

        def determine_wants(
            refs: Mapping[Ref, ObjectID], depth: int | None = None
        ) -> list[ObjectID]:
            if only_branches_and_tags:
                refs = {
                    ref: sha
                    for ref, sha in refs.items()
                    if ref == b"HEAD" or ref.startswith((b"refs/heads/", b"refs/tags/"))
                }
            return local.object_store.determine_wants_all(refs, depth)

        with local:
            result: FetchPackResult = client.fetch(
                path, local, determine_wants=determine_wants
            )
            return result

    @staticmethod
    def _clone_legacy(url: str, refspec: GitRefSpec, target: Path) -> Repo:
        """
        Helper method to facilitate fallback to using system provided git client via
        subprocess calls.
        """
        from poetry.vcs.git.system import SystemGit

        logger.debug("Cloning '%s' using system git client", url)

        if target.exists():
            remove_directory(path=target, force=True)

        revision = refspec.tag or refspec.branch or refspec.revision or "HEAD"

        try:
            SystemGit.clone(url, target)
        except CalledProcessError as e:
            raise PoetryRuntimeError.create(
                reason=f"<error>Failed to clone <info>{url}</>, check your git configuration and permissions for this repository.</>",
                exception=e,
                info=[
                    ERROR_MESSAGE_NOTE,
                    ERROR_MESSAGE_PROBLEMS_SECTION_START_NETWORK_ISSUES,
                    ERROR_MESSAGE_BAD_REMOTE.format(remote=url),
                ],
            )

        if revision:
            revision = revision.removeprefix("refs/heads/")
            revision = revision.removeprefix("refs/tags/")

        checkout_revision = revision
        if refspec.is_sha_full and revision == refspec.revision:
            # "git checkout <sha>" prefers a local branch named like the sha,
            # "<sha>~0" is not a branch name, so git does not look for one
            checkout_revision = f"{revision}~0"

        try:
            SystemGit.checkout(checkout_revision, target)
        except CalledProcessError as e:
            raise PoetryRuntimeError.create(
                reason=f"<error>Failed to checkout {url} at '{revision}'.</>",
                exception=e,
                info=[
                    ERROR_MESSAGE_NOTE,
                    ERROR_MESSAGE_PROBLEMS_SECTION_START_NETWORK_ISSUES,
                    ERROR_MESSAGE_BAD_REVISION.format(revision=revision),
                ],
            )

        if (target / ".gitmodules").exists():
            Git._update_submodules_legacy(url, target)

        repo = Repo(str(target))
        return repo

    @staticmethod
    def _update_submodules_legacy(url: str, target: Path) -> None:
        """
        Helper method to clone the submodules of an already checked out repository
        using the system git client.
        """
        from poetry.vcs.git.system import SystemGit

        error: CalledProcessError | None = None
        mismatched: list[str] = []
        try:
            SystemGit.update_submodules(target)
            # Git checks out a branch instead of the recorded commit if the default
            # branch of the submodule is named like the commit.
            mismatched = Git._get_mismatched_submodules(target)
        except CalledProcessError as e:
            error = e

        if error or mismatched:
            # Do not keep the clone. Otherwise, it would be reused the next time
            # because the revision of the parent repository is correct.
            remove_directory(target, force=True)

            info = [ERROR_MESSAGE_NOTE]
            if mismatched:
                info.append(
                    "The following submodules are not at the recorded commit:\n"
                    + "\n".join(mismatched)
                )
            raise PoetryRuntimeError.create(
                reason=f"<error>Failed to clone the submodules of <info>{url}</>.</>",
                exception=error,
                info=info,
            )

    @classmethod
    def _has_valid_submodules(cls, path: Path) -> bool:
        """
        Helper method to check if all submodules (recursively) are cloned
        and at the recorded commit.
        """
        try:
            return not cls._get_mismatched_submodules(path, allow_missing=False)
        except (NotGitRepository, AssertionError, KeyError):
            # something is wrong with a submodule
            return False

    @classmethod
    def _get_mismatched_submodules(
        cls, path: Path, *, allow_missing: bool = True
    ) -> list[str]:
        """
        Helper method to find submodules (recursively) whose checked out commit
        is not the commit that is recorded in the parent repository.
        """
        mismatched = []
        for submodule in cls._get_submodules(cls.as_repo(path)):
            submodule_path = path / submodule.path
            if not (submodule_path / ".git").exists():
                # not cloned, for example because of "update = none"
                if not allow_missing:
                    mismatched.append(f"- {submodule_path}: missing")
                continue
            revision = cls.get_revision(cls.as_repo(submodule_path))
            expected = submodule.revision
            with cls.as_repo(submodule_path) as repo, contextlib.suppress(KeyError):
                # usually a commit, but it may also be the id of an annotated tag
                tag_or_commit = ObjectID(expected.encode("utf-8"))
                expected = peel_sha(repo.object_store, tag_or_commit)[1].id.decode()
            if revision != expected:
                mismatched.append(
                    f"- {submodule_path}: {revision} instead of {expected}"
                )
            mismatched.extend(
                cls._get_mismatched_submodules(
                    submodule_path, allow_missing=allow_missing
                )
            )
        return mismatched

    @classmethod
    def _clone(cls, url: str, refspec: GitRefSpec, target: Path) -> Repo:
        """
        Helper method to clone a remove repository at the given `url` at the specified
        ref spec.
        """
        local: Repo
        if not target.exists():
            local = Repo.init(str(target), mkdir=True)
            porcelain.remote_add(local, "origin", url)
        else:
            local = Repo(str(target))

        # Everyone can add commits to a public GitHub repository by opening a pull
        # request. Do not fetch them if we have to search for a commit by its prefix.
        remote_refs = cls._fetch_remote_refs(
            url=url, local=local, only_branches_and_tags=refspec.is_sha_short
        )

        logger.debug(
            "Cloning <c2>%s</> at '<c2>%s</>' to <c1>%s</>", url, refspec.key, target
        )

        try:
            refspec.resolve(remote_refs=remote_refs, repo=local)
        except KeyError:  # branch / ref does not exist
            raise PoetryRuntimeError.create(
                reason=f"<error>Failed to clone {url} at '{refspec.key}', verify ref exists on remote.</>",
                info=[
                    ERROR_MESSAGE_NOTE,
                    ERROR_MESSAGE_PROBLEMS_SECTION_START_NETWORK_ISSUES,
                    ERROR_MESSAGE_BAD_REVISION.format(revision=refspec.key),
                ],
            )

        try:
            # ensure local HEAD matches remote
            ref = remote_refs.refs[Ref(b"HEAD")]
            if ref is not None:
                local.refs[Ref(b"HEAD")] = ref
        except ValueError:
            raise PoetryRuntimeError.create(
                reason=f"<error>Failed to clone {url} at '{refspec.key}', verify ref exists on remote.</>",
                info=[
                    ERROR_MESSAGE_NOTE,
                    ERROR_MESSAGE_PROBLEMS_SECTION_START_NETWORK_ISSUES,
                    ERROR_MESSAGE_BAD_REVISION.format(revision=refspec.key),
                    f"\nThis particular error is prevalent when {refspec.key} could not be resolved to a specific commit sha.",
                ],
            )

        if refspec.is_ref:
            # set ref to current HEAD
            local.refs[refspec.ref] = local.refs[Ref(b"HEAD")]

        for base, prefix in {
            (Ref(b"refs/remotes/origin"), b"refs/heads/"),
            (Ref(b"refs/tags"), b"refs/tags/"),
        }:
            try:
                local.refs.import_refs(
                    base=base,
                    other={
                        Ref(n[len(prefix) :]): v
                        for (n, v) in remote_refs.refs.items()
                        if n.startswith(prefix)
                        and not n.endswith(PEELED_TAG_SUFFIX)
                        and v is not None
                    },
                )
            except FileLocked as e:

                def to_str(path: bytes | str) -> str:
                    if isinstance(path, bytes):
                        path = path.decode()
                    return path.replace(os.sep * 2, os.sep)

                raise PoetryRuntimeError.create(
                    # <https://github.com/jelmer/dulwich/pull/2045> should clean up the
                    # ignore.
                    reason=(
                        f"<error>Failed to clone {url} at '{refspec.key}',"
                        f" unable to acquire file lock for {to_str(e.filename)}.</>"
                    ),
                    info=[
                        ERROR_MESSAGE_NOTE,
                        ERROR_MESSAGE_PROBLEMS_SECTION_START,
                        ERROR_MESSAGE_FILE_LOCK.format(
                            lock_file=to_str(e.lockfilename)
                        ),
                    ],
                )

        try:
            with local:
                local.get_worktree().reset_index()
        except (AssertionError, KeyError) as e:
            # this implies the ref we need does not exist or is invalid
            if isinstance(e, KeyError):
                # the local copy is at a bad state, lets remove it
                logger.debug(
                    "Removing local clone (<c1>%s</>) of repository as it is in a"
                    " broken state.",
                    local.path,
                )
                remove_directory(Path(local.path), force=True)

            if isinstance(e, AssertionError) and "Invalid object name" not in str(e):
                raise

            raise PoetryRuntimeError.create(
                reason=f"<error>Failed to clone {url} at '{refspec.key}', verify ref exists on remote.</>",
                info=[
                    ERROR_MESSAGE_NOTE,
                    ERROR_MESSAGE_PROBLEMS_SECTION_START_NETWORK_ISSUES,
                    ERROR_MESSAGE_BAD_REVISION.format(revision=refspec.key),
                ],
                exception=e,
            )

        return local

    @classmethod
    def _clone_submodules(cls, repo: Repo) -> None:
        """
        Helper method to identify configured submodules and clone them recursively.
        """
        repo_root = Path(repo.path)
        for submodule in cls._get_submodules(repo):
            path_absolute = repo_root / submodule.path
            source_root = path_absolute.parent
            source_root.mkdir(parents=True, exist_ok=True)
            cls.clone(
                url=submodule.url,
                source_root=source_root,
                name=path_absolute.name,
                revision=submodule.revision,
                clean=path_absolute.exists()
                and not path_absolute.joinpath(".git").is_dir(),
            )

    @classmethod
    def _get_submodules(cls, repo: Repo) -> list[SubmoduleInfo]:
        modules_config = Path(repo.path, ".gitmodules")

        if not modules_config.exists():
            return []

        config = ConfigFile.from_path(str(modules_config))

        submodules: list[SubmoduleInfo] = []
        for path, url, name in parse_submodules(config):
            url_str = url.decode("utf-8")
            path_str = path.decode("utf-8")
            name_str = name.decode("utf-8")

            if RELATIVE_SUBMODULE_REGEX.search(url_str):
                url_str = urlpathjoin(f"{cls.get_remote_url(repo)}/", url_str)

            with repo:
                index = repo.open_index()

                try:
                    entry = index[path]
                except KeyError:
                    logger.debug(
                        "Skip submodule %s in %s, path %s not found",
                        name,
                        repo.path,
                        path,
                    )
                    continue

                assert isinstance(entry, IndexEntry)

                if not S_ISGITLINK(entry.mode):
                    # Like git, only consider paths that are recorded as submodules.
                    # In particular, never clone into the target of a symlink.
                    logger.debug(
                        "Skip submodule %s in %s, path %s is not a submodule",
                        name,
                        repo.path,
                        path,
                    )
                    continue

                revision = entry.sha.decode("utf-8")

            submodules.append(
                SubmoduleInfo(
                    path=path_str,
                    url=url_str,
                    name=name_str,
                    revision=revision,
                )
            )

        return submodules

    @staticmethod
    def is_using_legacy_client() -> bool:
        from poetry.config.config import Config

        legacy_client: bool = Config.create().get("system-git-client", False)
        return legacy_client

    @staticmethod
    def get_default_source_root() -> Path:
        from poetry.config.config import Config

        return Path(Config.create().get("cache-dir")) / "src"

    @classmethod
    def clone(
        cls,
        url: str,
        name: str | None = None,
        branch: str | None = None,
        tag: str | None = None,
        revision: str | None = None,
        source_root: Path | None = None,
        clean: bool = False,
    ) -> Repo:
        source_root = source_root or cls.get_default_source_root()

        name = name or cls.get_name_from_source_url(url=url)
        target = source_root / name
        # The target may be removed below, so it must be a direct child of the source
        # root. Names that only consist of dots and spaces are never valid because
        # Windows ignores trailing dots and spaces.
        if not target.name.strip(". ") or target.parent != source_root:
            raise PoetryRuntimeError.create(
                reason=(
                    f"<error>Failed to clone <info>{url}</>,"
                    f" '{name}' is not a valid directory name.</>"
                ),
                info=[ERROR_MESSAGE_NOTE],
            )

        source_root.mkdir(parents=True, exist_ok=True)
        refspec = GitRefSpec(branch=branch, revision=revision, tag=tag)

        if target.exists():
            if clean:
                # force clean the local copy if it exists, do not reuse
                remove_directory(target, force=True)
            else:
                # check if the current local copy matches the requested ref spec
                try:
                    current_repo = Repo(str(target))

                    with current_repo:
                        # we use peeled sha here to ensure tags are resolved consistently
                        current_sha = current_repo.get_peeled(Ref(b"HEAD")).decode(
                            "utf-8"
                        )
                except (NotGitRepository, AssertionError, KeyError):
                    # something is wrong with the current checkout, clean it
                    remove_directory(target, force=True)
                else:
                    if not is_revision_sha(revision=current_sha):
                        # head is not a sha, this will cause issues later, lets reset
                        remove_directory(target, force=True)
                    elif (
                        refspec.is_sha
                        and refspec.revision is not None
                        and current_sha.startswith(refspec.revision)
                    ):
                        # if revision is used short-circuit remote fetch head matches
                        if cls._has_valid_submodules(target):
                            return current_repo
                        # submodules are missing or outdated, clone again
                        remove_directory(target, force=True)
                    elif refspec.is_sha_short:
                        # the local copy may contain commits that are neither part of
                        # a branch nor a tag, do not search for a short sha in there
                        remove_directory(target, force=True)

        try:
            if not cls.is_using_legacy_client():
                local = cls._clone(url=url, refspec=refspec, target=target)
                cls._clone_submodules(repo=local)
                return local
        except HTTPUnauthorized:
            # we do this here to handle http authenticated repositories as dulwich
            # does not currently support using credentials from git-credential helpers.
            # upstream issue: https://github.com/jelmer/dulwich/issues/873
            #
            # this is a little inefficient, however preferred as this is transparent
            # without additional configuration or changes for existing projects that
            # use http basic auth credentials.
            logger.debug(
                "Unable to fetch from private repository '%s', falling back to"
                " system git",
                url,
            )

        # fallback to legacy git client
        return cls._clone_legacy(url=url, refspec=refspec, target=target)


def urlpathjoin(base: str, path: str) -> str:
    """
    Allow any URL to be joined with a path

    This works around an issue with urllib.parse.urljoin where it only handles
    relative URLs for protocols contained in urllib.parse.uses_relative. As it
    happens common protocols used with git, like ssh or git+ssh are not in that
    list.

    Thus we need to implement our own version of urljoin that handles all URLs
    protocols. This is accomplished by using urlparse and urlunparse to split
    the URL into its components, join the path, and then reassemble the URL.

    See: https://github.com/python-poetry/poetry/issues/6499#issuecomment-1564712609
    """
    # An scp-like SSH address such as "git@github.com:org/repo.git" is not a
    # URL, so urlparse() must not see it: it would put the host in the path
    # (or, without a username, mistake the host for a scheme), split a
    # bracketed IPv6 host at its first colon, and treat "?" or "#" in the
    # path as query/fragment markers. Joining a relative path that climbs
    # past the first path segment (e.g. "../../other") would then drop the
    # host entirely. Detect the "[user@]host:" prefix first -- for an IPv6
    # host the separator is the colon after the closing bracket -- keep it
    # aside, and join only the literal path after it, as git resolves it.
    if "://" not in base:
        bracket = base.find("]:")
        if bracket != -1 and "/" not in base[:bracket]:
            separator = bracket + 1
        else:
            colon, slash = base.find(":"), base.find("/")
            separator = colon if 0 < colon and (slash == -1 or colon < slash) else -1
        if separator > 0:
            prefix, rest = base[:separator], base[separator + 1 :]
            if not path:
                return base
            if path.startswith("/"):
                segments: list[str] = []
            else:
                segments = [segment for segment in rest.split("/") if segment]
                if not rest.endswith("/"):
                    segments = segments[:-1]
            for segment in path.split("/"):
                if segment == "..":
                    if segments:
                        segments.pop()
                elif segment and segment != ".":
                    segments.append(segment)
            joined = "/".join(segments)
            if path.endswith(("/", "/.", "/..")) and joined:
                joined += "/"
            if rest.startswith("/") or path.startswith("/"):
                joined = f"/{joined}"
            return f"{prefix}:{joined}"
    parsed_base = urlparse(base)
    new = parsed_base._replace(
        path=urljoin(parsed_base.path, path), params="", query="", fragment=""
    )
    return urlunparse(new)


@dataclasses.dataclass
class SubmoduleInfo:
    path: str
    url: str
    name: str
    revision: str
