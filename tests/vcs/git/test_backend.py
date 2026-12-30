from __future__ import annotations

import itertools
import shutil

from pathlib import Path
from typing import TYPE_CHECKING
from typing import cast

import pytest

from dulwich.client import FetchPackResult
from dulwich.errors import NotGitRepository
from dulwich.objects import ObjectID
from dulwich.refs import HEADREF
from dulwich.refs import Ref
from dulwich.repo import Repo

from poetry.console.exceptions import PoetryRuntimeError
from poetry.utils.helpers import remove_directory
from poetry.vcs.git.backend import Git
from poetry.vcs.git.backend import GitRefSpec
from poetry.vcs.git.backend import is_revision_sha
from poetry.vcs.git.backend import peeled_tag
from poetry.vcs.git.backend import urlpathjoin
from tests.helpers import MOCK_DEFAULT_GIT_REVISION


if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from tests.vcs.git.git_fixture import TempRepoFixture


VALID_SHA = "c5c7624ef64f34d9f50c3b7e8118f7f652fddbbd"

FULL_SHA_MAIN = "f7c3bc1d808e04732adf679965ccc34ca7ae3441"
FULL_SHA_TAG = "d4f6c2a8b9e1073451f28c96a5db7e3f9c2a8b7e"
FULL_SHA_256 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
SHORT_SHA = "f7c3bc1d"


def add_ref_named_like_init_commit(
    temp_repo: TempRepoFixture, ref_type: str, upper_case: bool = False
) -> str:
    """
    Add a tag or a branch to the repository that is named like the full sha
    of the init commit (in upper case if requested) but points to the head
    commit. For "default-branch", the branch is also made the default branch
    of the repository.
    """
    revision = temp_repo.init_commit
    if upper_case:
        revision = revision.upper()
    prefix = "refs/tags/" if ref_type == "tag" else "refs/heads/"
    ref = Ref(f"{prefix}{revision}".encode())
    temp_repo.repo.refs[ref] = ObjectID(temp_repo.head_commit.encode())
    if ref_type == "default-branch":
        temp_repo.repo.refs.set_symbolic_ref(HEADREF, ref)

    return revision


@pytest.fixture()
def repo_mock(mocker: MockerFixture) -> Repo:
    repo = mocker.MagicMock(spec=Repo)

    repo.get_config.return_value.get.return_value = (
        b"https://github.com/python-poetry/poetry.git"
    )

    repo.head.return_value = MOCK_DEFAULT_GIT_REVISION.encode("utf-8")

    # Mock object store for short SHA resolution
    repo.object_store = mocker.MagicMock()
    repo.object_store.iter_prefix.return_value = [FULL_SHA_MAIN.encode()]

    return cast("Repo", repo)


@pytest.fixture()
def fetch_pack_result(mocker: MockerFixture) -> FetchPackResult:
    mock_fetch_pack_result = mocker.MagicMock(spec=FetchPackResult)
    mock_fetch_pack_result.refs = {
        b"refs/heads/main": FULL_SHA_MAIN.encode(),
        b"refs/heads/feature": b"a9b8c7d6e5f4321098765432109876543210abcd",
        b"refs/tags/v1.0.0": FULL_SHA_TAG.encode(),
        peeled_tag(b"refs/tags/v1.0.0"): FULL_SHA_TAG.encode(),
        b"HEAD": FULL_SHA_MAIN.encode(),
    }
    mock_fetch_pack_result.symrefs = {b"HEAD": b"refs/heads/main"}

    return cast("FetchPackResult", mock_fetch_pack_result)


def test_invalid_revision_sha() -> None:
    result = is_revision_sha("invalid_input")
    assert result is False


def test_valid_revision_sha() -> None:
    result = is_revision_sha(VALID_SHA)
    assert result is True


def test_invalid_revision_sha_min_len() -> None:
    result = is_revision_sha("c5c7")
    assert result is False


def test_invalid_revision_sha_max_len() -> None:
    result = is_revision_sha(VALID_SHA + "42")
    assert result is False


@pytest.mark.parametrize(
    ("url"),
    [
        "git@github.com:python-poetry/poetry.git",
        "https://github.com/python-poetry/poetry.git",
        "https://github.com/python-poetry/poetry",
        "https://github.com/python-poetry/poetry/",
    ],
)
def test_get_name_from_source_url(url: str) -> None:
    name = Git.get_name_from_source_url(url)
    assert name == "poetry"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/demo/legit", "legit"),
        ("https://github.com/demo/legit.git", "legit"),
        ("https://github.com/demo/foo-git", "foo-git"),
        ("git@github.com:demo/foo-git.git", "foo-git"),
        ("file:///path/to/demo/.git", "demo"),
        ("file:///path/to/demo/.git/", "demo"),
    ],
)
def test_get_name_from_source_url_ending_in_git(url: str, expected: str) -> None:
    assert Git.get_name_from_source_url(url) == expected


@pytest.mark.parametrize("tag", ["my-tag", b"my-tag"], ids=["str", "bytes"])
def test_peeled_tag(tag: str | bytes) -> None:
    tag_ref = peeled_tag(tag)
    assert tag_ref == b"my-tag^{}"


def test_get_remote_url(repo_mock: Repo) -> None:
    assert (
        Git.get_remote_url(repo_mock) == "https://github.com/python-poetry/poetry.git"
    )


def test_get_revision(repo_mock: Repo) -> None:
    assert Git.get_revision(repo_mock) == MOCK_DEFAULT_GIT_REVISION


def test_info(repo_mock: Repo) -> None:
    info = Git.info(repo_mock)

    assert info.origin == "https://github.com/python-poetry/poetry.git"
    assert (
        info.revision == MOCK_DEFAULT_GIT_REVISION
    )  # revision already mocked in helper


@pytest.mark.parametrize(
    "url, path, expected_result",
    [
        (
            "ssh://git@github.com/org/repo",
            "../other-repo",
            "ssh://git@github.com/other-repo",
        ),
        (
            "ssh://git@github.com/org/repo/",
            "../other-repo",
            "ssh://git@github.com/org/other-repo",
        ),
        # scp-like SSH addresses: the host must survive a relative path that
        # climbs past the first path segment, as with a submodule url of
        # "../../other-repo" in a repository cloned from
        # git@github.com:org/repo.git (git resolves it to
        # git@github.com:other-repo).
        (
            "git@github.com:org/repo.git/",
            "../other-repo",
            "git@github.com:org/other-repo",
        ),
        (
            "git@github.com:org/repo.git/",
            "./other-repo",
            "git@github.com:org/repo.git/other-repo",
        ),
        (
            "git@github.com:org/repo.git/",
            "../../other-repo",
            "git@github.com:other-repo",
        ),
        (
            "git@github.com:/org/repo.git/",
            "../../other-repo",
            "git@github.com:/other-repo",
        ),
        # The separator of a bracketed IPv6 host is the colon after "]",
        # not a colon inside the address.
        (
            "git@[2001:db8::1]:org/repo.git/",
            "../../other-repo",
            "git@[2001:db8::1]:other-repo",
        ),
        # Without a username the host is not a URL scheme.
        (
            "github.com:/org/repo.git/",
            "../../../other-repo",
            "github.com:/other-repo",
        ),
        # "?" and "#" are literal path characters in an scp-like address,
        # not query/fragment markers.
        (
            "git@github.com:org/repo?x/",
            "./other-repo",
            "git@github.com:org/repo?x/other-repo",
        ),
        (
            "git@github.com:org/repo#x/",
            "./other-repo",
            "git@github.com:org/repo#x/other-repo",
        ),
    ],
)
def test_urlpathjoin(url: str, path: str, expected_result: str) -> None:
    result = urlpathjoin(url, path)
    assert result == expected_result


def test_git_refspec() -> None:
    git_ref = GitRefSpec("main", "1234", "v2")

    assert git_ref.branch == "main"
    assert git_ref.revision == "1234"
    assert git_ref.tag == "v2"
    assert git_ref.ref == b"HEAD"


@pytest.mark.parametrize(
    "refspec, expected_ref, expected_branch, expected_revision, expected_tag",
    [
        # Basic parameter tests
        (
            GitRefSpec(branch="main"),
            b"refs/heads/main",
            "main",
            None,
            None,
        ),
        (
            GitRefSpec(tag="v1.0.0"),
            peeled_tag(b"refs/tags/v1.0.0"),
            None,
            None,
            "v1.0.0",
        ),
        (
            GitRefSpec(branch="refs/heads/feature"),
            b"refs/heads/feature",
            "refs/heads/feature",
            None,
            None,
        ),
        # Cross-parameter resolution tests
        (
            GitRefSpec(revision="v1.0.0"),
            peeled_tag(b"refs/tags/v1.0.0"),
            None,
            None,
            "v1.0.0",
        ),
        (
            GitRefSpec(revision="main"),
            b"refs/heads/main",
            "main",
            None,
            None,
        ),
        (
            GitRefSpec(branch="v1.0.0"),
            peeled_tag(b"refs/tags/v1.0.0"),
            None,
            None,
            "v1.0.0",
        ),
        (
            GitRefSpec(revision="refs/heads/main"),
            b"refs/heads/main",
            "refs/heads/main",
            None,
            None,
        ),
        # SHA resolution tests with realistic values
        (
            GitRefSpec(revision=SHORT_SHA),
            b"refs/heads/main",
            None,
            FULL_SHA_MAIN,
            None,
        ),
        (
            GitRefSpec(revision=FULL_SHA_MAIN),
            b"refs/heads/main",
            None,
            FULL_SHA_MAIN,
            None,
        ),
    ],
)
def test_git_ref_spec_resolve(
    fetch_pack_result: FetchPackResult,
    repo_mock: Repo,
    refspec: GitRefSpec,
    expected_ref: bytes,
    expected_branch: str | None,
    expected_revision: str | None,
    expected_tag: str | None,
) -> None:
    refspec.resolve(fetch_pack_result, repo_mock)

    assert refspec.ref == expected_ref
    assert refspec.branch == expected_branch
    assert refspec.revision == expected_revision
    assert refspec.tag == expected_tag


@pytest.mark.parametrize(
    "revision",
    [FULL_SHA_MAIN, FULL_SHA_256, FULL_SHA_MAIN.upper(), FULL_SHA_256.upper()],
    ids=["sha1", "sha256", "sha1-upper-case", "sha256-upper-case"],
)
@pytest.mark.parametrize("ref_prefix", ["refs/tags/", "refs/heads/"])
def test_git_ref_spec_resolve_full_sha_ignores_ref_with_same_name(
    fetch_pack_result: FetchPackResult,
    repo_mock: Repo,
    revision: str,
    ref_prefix: str,
) -> None:
    ref = Ref(f"{ref_prefix}{revision}".encode())
    fetch_pack_result.refs[ref] = ObjectID(FULL_SHA_TAG.encode())

    refspec = GitRefSpec(revision=revision)
    refspec.resolve(fetch_pack_result, repo_mock)

    assert refspec.revision == revision.lower()
    assert refspec.branch is None
    assert refspec.tag is None
    assert fetch_pack_result.refs[HEADREF] == revision.lower().encode()


@pytest.mark.skip_git_mock
def test_clone_success(tmp_path: Path, temp_repo: TempRepoFixture) -> None:
    source_root_dir = tmp_path / "test-repo"
    Git.clone(
        url=temp_repo.path.as_uri(), source_root=source_root_dir, name="clone-test"
    )

    target_dir = source_root_dir / "clone-test"
    assert (target_dir / ".git").is_dir()


def create_commits_with_same_prefix(temp_repo: TempRepoFixture) -> tuple[str, str]:
    """
    Create two children of the init commit whose ids start with the same 5 characters.

    The first one has the content of the init commit,
    the second one has the content of the head commit.
    """
    from dulwich.objects import Commit

    object_store = temp_repo.repo.object_store
    init_commit = temp_repo.repo[temp_repo.init_commit.encode()]
    head_commit = temp_repo.repo[temp_repo.head_commit.encode()]
    assert isinstance(init_commit, Commit)
    assert isinstance(head_commit, Commit)

    commits: tuple[dict[bytes, Commit], dict[bytes, Commit]] = ({}, {})
    for i in itertools.count():
        for tree, own, other in (
            (init_commit.tree, commits[0], commits[1]),
            (head_commit.tree, commits[1], commits[0]),
        ):
            commit = Commit()
            commit.tree = tree
            commit.parents = [init_commit.id]
            commit.author = commit.committer = b"User <user@example.com>"
            commit.author_time = commit.commit_time = 0
            commit.author_timezone = commit.commit_timezone = 0
            commit.message = str(i).encode()
            prefix = commit.id[:5]
            own[prefix] = commit
            if prefix in other:
                first, second = commits[0][prefix], commits[1][prefix]
                object_store.add_object(first)
                object_store.add_object(second)
                return first.id.decode(), second.id.decode()

    raise AssertionError("unreachable")


@pytest.mark.skip_git_mock
@pytest.mark.parametrize("ref_type", ["branch", "ancestor", "tag", "annotated-tag"])
@pytest.mark.parametrize("reuse_clone", [False, True])
def test_clone_short_sha_ignores_pull_request_with_same_prefix(
    tmp_path: Path, temp_repo: TempRepoFixture, ref_type: str, reuse_clone: bool
) -> None:
    from dulwich import porcelain

    repo = temp_repo.repo
    expected, pull_request = create_commits_with_same_prefix(temp_repo)
    repo[Ref(b"refs/pull/1/head")] = pull_request.encode()
    if ref_type == "tag":
        repo[Ref(b"refs/tags/v2")] = expected.encode()
    elif ref_type == "annotated-tag":
        porcelain.tag_create(
            repo,
            b"v2",
            author=b"User <user@example.com>",
            message=b"v2",
            annotated=True,
            objectish=expected.encode(),
            sign=False,
        )
    else:
        branch = Ref(b"refs/heads/feature")
        repo[branch] = expected.encode()
        if ref_type == "ancestor":
            repo.get_worktree().commit(
                message=b"child",
                committer=b"User <user@example.com>",
                author=b"User <user@example.com>",
                ref=branch,
                no_verify=True,
                sign=False,
            )
            assert repo.refs[branch] != expected.encode()

    source_root_dir = tmp_path / "test-repo"

    def clone(revision: str) -> Repo:
        return Git.clone(
            url=temp_repo.path.as_uri(),
            revision=revision,
            name="clone-test",
            source_root=source_root_dir,
        )

    if reuse_clone:
        # a full sha fetches all refs including the pull request
        with clone(temp_repo.middle_commit) as existing:
            assert existing[pull_request.encode()].id == pull_request.encode()

    assert Git.get_revision(clone(expected[:5])) == expected


@pytest.mark.skip_git_mock
def test_clone_short_sha_only_in_pull_request_fails(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    _, pull_request = create_commits_with_same_prefix(temp_repo)
    ref = Ref(b"refs/pull/1/head")
    temp_repo.repo[ref] = pull_request.encode()

    with pytest.raises(PoetryRuntimeError, match="verify ref exists on remote"):
        Git.clone(
            url=temp_repo.path.as_uri(),
            revision=pull_request[:5],
            name="clone-test",
            source_root=tmp_path / "test-repo",
        )


@pytest.mark.skip_git_mock
def test_clone_short_sha_reuses_matching_clone(
    tmp_path: Path, temp_repo: TempRepoFixture, mocker: MockerFixture
) -> None:
    fetch = mocker.spy(Git, "_fetch_remote_refs")

    for _ in range(2):
        repo = Git.clone(
            url=temp_repo.path.as_uri(),
            revision=temp_repo.middle_commit[:6],
            name="clone-test",
            source_root=tmp_path / "test-repo",
        )
        assert Git.get_revision(repo) == temp_repo.middle_commit

    assert fetch.call_count == 1


@pytest.mark.skip_git_mock
def test_clone_ambiguous_short_sha_fails(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    first, second = create_commits_with_same_prefix(temp_repo)
    temp_repo.repo[Ref(b"refs/heads/first")] = first.encode()
    temp_repo.repo[Ref(b"refs/heads/second")] = second.encode()

    with pytest.raises(PoetryRuntimeError, match="is ambiguous") as exc_info:
        Git.clone(
            url=temp_repo.path.as_uri(),
            revision=first[:5],
            name="clone-test",
            source_root=tmp_path / "test-repo",
        )

    text = exc_info.value.get_text(debug=True)
    assert first in text
    assert second in text


@pytest.mark.skip_git_mock
def test_short_sha_not_in_head(tmp_path: Path, temp_repo: TempRepoFixture) -> None:
    source_root_dir = tmp_path / "test-repo"
    Git.clone(
        url=temp_repo.path.as_uri(),
        revision=temp_repo.middle_commit[:6],
        name="clone-test",
        source_root=source_root_dir,
    )

    target_dir = source_root_dir / "clone-test"
    assert (target_dir / ".git").is_dir()


@pytest.mark.skip_git_mock
@pytest.mark.parametrize("ref_type", ["tag", "branch", "default-branch"])
@pytest.mark.parametrize("upper_case", [False, True])
def test_clone_full_sha_ignores_ref_with_same_name(
    tmp_path: Path, temp_repo: TempRepoFixture, ref_type: str, upper_case: bool
) -> None:
    revision = add_ref_named_like_init_commit(temp_repo, ref_type, upper_case)

    source_root_dir = tmp_path / "test-repo"
    cloned_repo = Git.clone(
        url=temp_repo.path.as_uri(),
        revision=revision,
        name="clone-test",
        source_root=source_root_dir,
    )

    target_dir = source_root_dir / "clone-test"
    assert Git.get_revision(cloned_repo) == temp_repo.init_commit
    assert (target_dir / "foo").is_file()
    assert not (target_dir / "third").exists()


@pytest.mark.skip_git_mock
def test_clone_full_sha_in_upper_case(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    source_root_dir = tmp_path / "test-repo"
    cloned_repo = Git.clone(
        url=temp_repo.path.as_uri(),
        revision=temp_repo.init_commit.upper(),
        name="clone-test",
        source_root=source_root_dir,
    )

    assert Git.get_revision(cloned_repo) == temp_repo.init_commit


@pytest.mark.skip_git_mock
def test_clone_full_sha_not_in_repository_fails_despite_tag_with_same_name(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    # VALID_SHA is not a commit of the repository, only the name of a tag
    tag_ref = Ref(f"refs/tags/{VALID_SHA}".encode())
    temp_repo.repo.refs[tag_ref] = ObjectID(temp_repo.head_commit.encode())

    with pytest.raises(
        PoetryRuntimeError, match=f"Failed to clone .* at '{VALID_SHA}'"
    ):
        Git.clone(
            url=temp_repo.path.as_uri(),
            revision=VALID_SHA,
            name="clone-test",
            source_root=tmp_path / "test-repo",
        )


@pytest.mark.skip_git_mock
def test_clone_submodule_ignores_tag_named_like_its_sha(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    from dulwich import porcelain
    from dulwich.index import index_entry_from_stat
    from dulwich.objects import S_IFGITLINK

    # the repository used as submodule has a tag named like the pinned sha
    submodule_sha = add_ref_named_like_init_commit(temp_repo, "tag")

    # Create a repository that pins the submodule to that sha
    source_path = tmp_path / "source-repo"
    source_path.mkdir()
    repo = Repo.init(str(source_path))

    gitmodules = source_path / ".gitmodules"
    gitmodules.write_text(
        f'[submodule "sub"]\n\tpath = sub\n\turl = {temp_repo.path.as_uri()}\n',
        encoding="utf-8",
    )
    porcelain.add(repo, str(gitmodules))

    submodule_path = source_path / "sub"
    submodule_path.mkdir()
    index = repo.open_index()
    index[b"sub"] = index_entry_from_stat(
        submodule_path.stat(), submodule_sha.encode(), mode=S_IFGITLINK
    )
    index.write()

    porcelain.commit(
        repo,
        message=b"Add submodule",
        author=b"Test <test@example.com>",
        committer=b"Test <test@example.com>",
        sign=False,
    )

    source_root_dir = tmp_path / "clone-root"
    Git.clone(url=source_path.as_uri(), source_root=source_root_dir, name="clone-test")

    submodule_dir = source_root_dir / "clone-test" / "sub"
    assert Git.get_revision(Git.as_repo(submodule_dir)) == submodule_sha
    assert (submodule_dir / "foo").is_file()
    assert not (submodule_dir / "third").exists()


@pytest.mark.skip_git_mock
def test_clone_existing_locked_tag(tmp_path: Path, temp_repo: TempRepoFixture) -> None:
    source_root_dir = tmp_path / "test-repo"
    source_url = temp_repo.path.as_uri()
    Git.clone(url=source_url, source_root=source_root_dir, name="clone-test")

    tag_ref = source_root_dir / "clone-test" / ".git" / "refs" / "tags" / "v1"
    assert tag_ref.is_file()

    tag_ref_lock = tag_ref.with_name("v1.lock")
    shutil.copy(tag_ref, tag_ref_lock)

    with pytest.raises(PoetryRuntimeError) as exc_info:
        Git.clone(url=source_url, source_root=source_root_dir, name="clone-test")

    expected_short = (
        f"Failed to clone {source_url} at 'refs/heads/main',"
        f" unable to acquire file lock for {tag_ref}."
    )
    assert str(exc_info.value) == expected_short
    assert exc_info.value.get_text(debug=True, strip=True) == (
        f"{expected_short}\n\n"
        "Note: This error arises from interacting with the specified vcs source"
        " and is likely not a Poetry issue.\n"
        "This issue could be caused by any of the following;\n\n"
        "- another process is holding the file lock\n"
        "- another process crashed while holding the file lock\n\n"
        f"Try again later or remove the {tag_ref_lock} manually"
        " if you are sure no other process is holding it."
    )


@pytest.mark.skip_git_mock
@pytest.mark.parametrize(
    "url_suffix", ["/..", "/../", "/.", "/...", "/.. ", "/../.git", "/...git"]
)
def test_clone_invalid_directory_name_does_not_remove_anything(
    tmp_path: Path, temp_repo: TempRepoFixture, url_suffix: str
) -> None:
    env_dir = tmp_path / "env"
    source_root_dir = env_dir / "src"
    other_clone = source_root_dir / "other"
    other_clone.mkdir(parents=True)
    env_file = env_dir / "pyvenv.cfg"
    env_file.touch()

    with pytest.raises(PoetryRuntimeError, match="is not a valid directory name"):
        Git.clone(url=temp_repo.path.as_uri() + url_suffix, source_root=source_root_dir)

    assert env_file.exists()
    assert other_clone.exists()


@pytest.mark.skip_git_mock
@pytest.mark.parametrize("name", ["..", "./..", "../other", "foo/../..", "/absolute"])
def test_clone_invalid_explicit_name(
    tmp_path: Path, temp_repo: TempRepoFixture, name: str
) -> None:
    source_root_dir = tmp_path / "src"

    with pytest.raises(PoetryRuntimeError, match="is not a valid directory name"):
        Git.clone(url=temp_repo.path.as_uri(), name=name, source_root=source_root_dir)

    assert not source_root_dir.exists()


@pytest.mark.skip_git_mock
def test_clone_url_ending_in_dot_git_keeps_other_clones(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    source_root_dir = tmp_path / "src"
    other_clone = source_root_dir / "other"
    other_clone.mkdir(parents=True)

    repo = Git.clone(
        url=(temp_repo.path / ".git").as_uri(), source_root=source_root_dir
    )

    assert Git.get_revision(repo) == temp_repo.head_commit
    assert (source_root_dir / temp_repo.path.name / "foo").is_file()
    assert other_clone.exists()


@pytest.mark.skip_git_mock
def test_clone_annotated_tag(tmp_path: Path) -> None:
    """Test cloning at an annotated tag (issue #10658)."""
    from dulwich import porcelain
    from dulwich.objects import Commit

    # Create a source repository with an annotated tag
    source_path = tmp_path / "source-repo"
    source_path.mkdir()
    repo = Repo.init(str(source_path))

    # Create initial commit
    test_file = source_path / "test.txt"
    test_file.write_text("test content", encoding="utf-8")
    porcelain.add(repo, str(test_file))
    expected_commit_sha = porcelain.commit(
        repo,
        message=b"Initial commit",
        author=b"Test <test@example.com>",
        committer=b"Test <test@example.com>",
        sign=False,
    )

    # Create an annotated tag
    porcelain.tag_create(
        repo,
        tag=b"v1.0.0",
        message=b"Release 1.0.0",
        author=b"Test <test@example.com>",
        annotated=True,
    )

    # Clone at the annotated tag
    source_root_dir = tmp_path / "clone-root"
    source_root_dir.mkdir()
    cloned_repo = Git.clone(
        url=source_path.as_uri(),
        source_root=source_root_dir,
        name="clone-test",
        tag="v1.0.0",
    )

    # Verify HEAD points to a commit, not a tag object
    head_sha = cloned_repo.refs[HEADREF]
    head_obj = cloned_repo.object_store[head_sha]
    assert isinstance(head_obj, Commit), (
        f"HEAD should point to a Commit, got {type(head_obj).__name__}"
    )
    # Verify it's the correct commit
    assert head_sha == expected_commit_sha, (
        f"HEAD should point to the expected commit {expected_commit_sha.hex()}, "
        f"got {head_sha.hex()}"
    )

    # Verify the clone succeeded and files are present
    clone_dir = source_root_dir / "clone-test"
    assert (clone_dir / ".git").is_dir()
    assert (clone_dir / "test.txt").exists()
    assert (clone_dir / "test.txt").read_text(encoding="utf-8") == "test content"


@pytest.mark.skip_git_mock
def test_clone_ignores_submodule_path_that_is_a_symlink(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    from dulwich import porcelain
    from dulwich.index import IndexEntry
    from dulwich.objects import Blob

    # unrelated repository that must not be changed
    other_path = tmp_path / "other-repo"
    other_path.mkdir()
    other_repo = Repo.init(str(other_path))
    (other_path / "file").touch()
    porcelain.add(other_repo, str(other_path / "file"))
    porcelain.commit(
        other_repo,
        message=b"Initial commit",
        author=b"Test <test@example.com>",
        committer=b"Test <test@example.com>",
        sign=False,
    )
    other_refs = other_repo.get_refs()

    # repository with a symlink to the unrelated repository as submodule path
    source_path = tmp_path / "source-repo"
    source_path.mkdir()
    repo = Repo.init(str(source_path))
    gitmodules = source_path / ".gitmodules"
    gitmodules.write_text(
        f'[submodule "link"]\n\tpath = link\n\turl = {temp_repo.path.as_uri()}\n',
        encoding="utf-8",
    )
    porcelain.add(repo, str(gitmodules))
    # Write the index entry directly, so that creating the repository
    # does not require the permission to create symlinks.
    link_blob = Blob.from_string(str(other_path).encode())
    repo.object_store.add_object(link_blob)
    index = repo.open_index()
    index[b"link"] = IndexEntry(
        ctime=0,
        mtime=0,
        dev=0,
        ino=0,
        mode=0o120000,
        uid=0,
        gid=0,
        size=len(link_blob.data),
        sha=link_blob.id,
    )
    index.write()
    porcelain.commit(
        repo,
        message=b"Add symlink as submodule",
        author=b"Test <test@example.com>",
        committer=b"Test <test@example.com>",
        sign=False,
    )

    source_root_dir = tmp_path / "clone-root"
    cloned_repo = Git.clone(
        url=source_path.as_uri(), source_root=source_root_dir, name="clone-test"
    )

    assert Git.get_revision(cloned_repo) == repo.head().decode()
    assert other_repo.get_refs() == other_refs


@pytest.mark.skip_git_mock
def test_clone_nested_annotated_tags(tmp_path: Path) -> None:
    """Test cloning at a tag that points to another tag (nested tags)."""
    from dulwich import porcelain
    from dulwich.objects import Commit
    from dulwich.objects import Tag

    # Create a source repository with nested annotated tags
    source_path = tmp_path / "source-repo"
    source_path.mkdir()
    repo = Repo.init(str(source_path))

    # Create initial commit
    test_file = source_path / "test.txt"
    test_file.write_text("nested tag test", encoding="utf-8")
    porcelain.add(repo, paths=[b"test.txt"])
    commit_sha = porcelain.commit(
        repo,
        message=b"Initial commit",
        committer=b"Test <test@example.com>",
        author=b"Test <test@example.com>",
        sign=False,
    )

    # Create first annotated tag pointing to the commit
    tag1 = Tag()
    tag1.name = b"v1.0.0"
    tag1.object = (Commit, commit_sha)
    tag1.message = b"First tag"
    tag1.tag_time = 1234567890
    tag1.tag_timezone = 0
    tag1.tagger = b"Test <test@example.com>"
    repo.object_store.add_object(tag1)
    repo.refs[Ref(b"refs/tags/v1.0.0")] = tag1.id

    # Create second annotated tag pointing to the first tag
    tag2 = Tag()
    tag2.name = b"v1.0.0-release"
    tag2.object = (Tag, tag1.id)
    tag2.message = b"Second tag (points to first tag)"
    tag2.tag_time = 1234567891
    tag2.tag_timezone = 0
    tag2.tagger = b"Test <test@example.com>"
    repo.object_store.add_object(tag2)
    repo.refs[Ref(b"refs/tags/v1.0.0-release")] = tag2.id

    # Clone at the nested tag
    source_root_dir = tmp_path / "clone-root"
    source_root_dir.mkdir()
    cloned_repo = Git.clone(
        url=source_path.as_uri(),
        source_root=source_root_dir,
        name="clone-test",
        tag="v1.0.0-release",
    )

    # Verify HEAD points to a commit, not a tag object
    head_sha = cloned_repo.refs[HEADREF]
    head_obj = cloned_repo.object_store[head_sha]
    assert isinstance(head_obj, Commit), (
        f"HEAD should point to a Commit (peeling nested tags), got {type(head_obj).__name__}"
    )

    # Verify it's the correct commit
    assert head_sha == commit_sha

    # Verify the clone succeeded and files are present
    clone_dir = source_root_dir / "clone-test"
    assert (clone_dir / ".git").is_dir()
    assert (clone_dir / "test.txt").exists()
    assert (clone_dir / "test.txt").read_text(encoding="utf-8") == "nested tag test"


@pytest.mark.parametrize(
    ("revision_input", "expected_checkout"),
    [
        ("refs/heads/main", "main"),
        ("refs/tags/v1.0", "v1.0"),
        ("abc123", "abc123"),
        ("HEAD", "HEAD"),
    ],
)
def test_clone_legacy_strips_ref_prefixes(
    tmp_path: Path,
    mocker: MockerFixture,
    revision_input: str,
    expected_checkout: str,
) -> None:
    """_clone_legacy must strip refs/heads/ and refs/tags/ before checkout."""
    mock_clone = mocker.patch("poetry.vcs.git.system.SystemGit.clone")
    mock_checkout = mocker.patch("poetry.vcs.git.system.SystemGit.checkout")
    mocker.patch("poetry.vcs.git.backend.Repo")

    target = tmp_path / "repo"
    refspec = GitRefSpec(revision=revision_input)

    Git._clone_legacy("https://example.com/repo.git", refspec, target)

    mock_clone.assert_called_once()
    mock_checkout.assert_called_once_with(expected_checkout, target)


@pytest.mark.skip_git_mock
@pytest.mark.skipif(shutil.which("git") is None, reason="This test requires git cli")
@pytest.mark.parametrize("ref_type", ["tag", "branch", "default-branch"])
@pytest.mark.parametrize("upper_case", [False, True])
def test_clone_legacy_full_sha_ignores_ref_with_same_name(
    tmp_path: Path, temp_repo: TempRepoFixture, ref_type: str, upper_case: bool
) -> None:
    revision = add_ref_named_like_init_commit(temp_repo, ref_type, upper_case)

    target_dir = tmp_path / "test-repo" / "clone-test"
    cloned_repo = Git._clone_legacy(
        temp_repo.path.as_uri(), GitRefSpec(revision=revision), target_dir
    )

    assert Git.get_revision(cloned_repo) == temp_repo.init_commit
    assert (target_dir / "foo").is_file()
    assert not (target_dir / "third").exists()


@pytest.mark.skip_git_mock
def test_clone_with_lfs_files(tmp_path: Path) -> None:
    """Test cloning a repository with Git LFS files (issue #8723)."""
    from dulwich import porcelain
    from dulwich.lfs import LFSStore

    # Create a source repository with LFS support
    source_path = tmp_path / "source-repo"
    source_path.mkdir()
    repo = Repo.init(str(source_path))

    # Set up LFS in the repository
    lfs_dir = source_path / ".git" / "lfs"
    lfs_dir.mkdir(parents=True)
    lfs_store = LFSStore.create(str(lfs_dir))

    # Configure .gitattributes to track large files with LFS
    gitattributes = source_path / ".gitattributes"
    gitattributes.write_text(
        "*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8"
    )
    porcelain.add(repo, str(gitattributes))

    # Create a regular file
    regular_file = source_path / "regular.txt"
    regular_file.write_text("This is a regular file", encoding="utf-8")
    porcelain.add(repo, str(regular_file))

    # Create an LFS file with a pointer
    lfs_content = b"This is a large binary file content for LFS storage"
    lfs_file = source_path / "large.bin"

    # Store the actual content in LFS store and create pointer
    lfs_object_id = lfs_store.write_object([lfs_content])
    lfs_pointer = (
        f"version https://git-lfs.github.com/spec/v1\n"
        f"oid sha256:{lfs_object_id}\n"
        f"size {len(lfs_content)}\n"
    )
    lfs_file.write_text(lfs_pointer, encoding="utf-8")
    porcelain.add(repo, str(lfs_file))

    # Commit the files
    porcelain.commit(
        repo,
        message=b"Add files with LFS support",
        author=b"Test <test@example.com>",
        committer=b"Test <test@example.com>",
        sign=False,
    )

    # Clone the repository
    source_root_dir = tmp_path / "clone-root"
    source_root_dir.mkdir()
    Git.clone(
        url=source_path.as_uri(),
        source_root=source_root_dir,
        name="clone-test",
    )

    # Verify the clone succeeded
    clone_dir = source_root_dir / "clone-test"
    assert (clone_dir / ".git").is_dir()

    # Verify regular file is present
    assert (clone_dir / "regular.txt").exists()
    assert (clone_dir / "regular.txt").read_text(
        encoding="utf-8"
    ) == "This is a regular file"

    # Verify .gitattributes is present
    assert (clone_dir / ".gitattributes").exists()
    assert "filter=lfs" in (clone_dir / ".gitattributes").read_text(encoding="utf-8")

    # Verify LFS file is present with actual content (not just pointer)
    # The LFS system should automatically retrieve the actual content
    assert (clone_dir / "large.bin").exists()
    lfs_file_content = (clone_dir / "large.bin").read_bytes()
    assert lfs_file_content == lfs_content


def commit_submodule(
    repo: Repo, url: str, revision: str, *, path: str = "sub", message: str = "commit"
) -> str:
    """Commit a (changed) submodule without using the git cli."""
    from dulwich import porcelain
    from dulwich.index import IndexEntry
    from dulwich.objects import S_IFGITLINK
    from dulwich.objects import ObjectID

    gitmodules = Path(repo.path) / ".gitmodules"
    gitmodules.write_text(
        f'[submodule "{path}"]\n\tpath = {path}\n\turl = {url}\n', encoding="utf-8"
    )
    porcelain.add(repo, str(gitmodules))
    index = repo.open_index()
    index[path.encode()] = IndexEntry(
        ctime=0,
        mtime=0,
        dev=0,
        ino=0,
        mode=S_IFGITLINK,
        uid=0,
        gid=0,
        size=0,
        sha=ObjectID(revision.encode()),
    )
    index.write()
    return porcelain.commit(
        repo,
        message=message.encode(),
        author=b"Test <test@example.com>",
        committer=b"Test <test@example.com>",
        sign=False,
    ).decode()


@pytest.fixture
def allow_file_submodules(monkeypatch: pytest.MonkeyPatch) -> None:
    # git does not allow submodules with file URLs by default
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")


@pytest.mark.skip_git_mock
@pytest.mark.skipif(shutil.which("git") is None, reason="This test requires git cli")
@pytest.mark.usefixtures("allow_file_submodules")
@pytest.mark.parametrize("change", ["revision", "url", "nested"])
def test_clone_legacy_uses_submodules_of_revision(
    tmp_path: Path, temp_repo: TempRepoFixture, change: str
) -> None:
    sub_url = temp_repo.path.as_uri()
    new_url = sub_url
    old_sub, new_sub = temp_repo.init_commit, temp_repo.head_commit
    sub_path = Path("sub")

    if change == "nested":
        nested = Repo.init(str(tmp_path / "nested-repo"), mkdir=True)
        old_sub = commit_submodule(nested, sub_url, old_sub)
        new_sub = commit_submodule(nested, sub_url, new_sub)
        sub_url = new_url = Path(nested.path).as_uri()
        sub_path = sub_path / "sub"
    elif change == "url":
        # the submodule of the default branch cannot be cloned at all
        new_url = (tmp_path / "does-not-exist").as_uri()

    source = Repo.init(str(tmp_path / "source-repo"), mkdir=True)
    locked = commit_submodule(source, sub_url, old_sub)
    commit_submodule(source, new_url, new_sub)

    target = tmp_path / "clone-test"
    cloned = Git._clone_legacy(
        Path(source.path).as_uri(), GitRefSpec(revision=locked), target
    )

    assert Git.get_revision(cloned) == locked
    revision = Git.get_revision(Git.as_repo(target / sub_path))
    assert revision == temp_repo.init_commit
    assert (target / sub_path / "foo").is_file()
    assert not (target / sub_path / "third").exists()


@pytest.mark.skip_git_mock
@pytest.mark.skipif(shutil.which("git") is None, reason="This test requires git cli")
@pytest.mark.usefixtures("allow_file_submodules")
def test_clone_legacy_ignores_submodule_missing_in_gitmodules(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    source = Repo.init(str(tmp_path / "source-repo"), mkdir=True)
    url = temp_repo.path.as_uri()
    # the second commit overwrites .gitmodules but keeps the first submodule
    commit_submodule(source, url, temp_repo.init_commit, path="missing")
    commit_submodule(source, url, temp_repo.init_commit, path="sub")

    target = tmp_path / "clone-test"
    Git._clone_legacy(Path(source.path).as_uri(), GitRefSpec(), target)

    assert (target / "sub" / "foo").is_file()
    assert not (target / "missing" / "foo").exists()


@pytest.mark.skip_git_mock
@pytest.mark.skipif(shutil.which("git") is None, reason="This test requires git cli")
@pytest.mark.usefixtures("allow_file_submodules")
def test_clone_legacy_submodule_recorded_as_annotated_tag(
    tmp_path: Path, temp_repo: TempRepoFixture
) -> None:
    from dulwich import porcelain

    porcelain.tag_create(
        temp_repo.repo,
        b"annotated",
        author=b"Test <test@example.com>",
        message=b"annotated",
        annotated=True,
        objectish=temp_repo.init_commit.encode(),
        sign=False,
    )
    tag_id = temp_repo.repo.refs[Ref(b"refs/tags/annotated")].decode()
    assert tag_id != temp_repo.init_commit

    source = Repo.init(str(tmp_path / "source-repo"), mkdir=True)
    commit_submodule(source, temp_repo.path.as_uri(), tag_id)

    target = tmp_path / "clone-test"
    Git._clone_legacy(Path(source.path).as_uri(), GitRefSpec(), target)

    revision = Git.get_revision(Git.as_repo(target / "sub"))
    assert revision == temp_repo.init_commit


@pytest.mark.skip_git_mock
@pytest.mark.skipif(shutil.which("git") is None, reason="This test requires git cli")
@pytest.mark.usefixtures("allow_file_submodules")
@pytest.mark.parametrize("problem", ["default-branch-named-like-commit", "missing"])
def test_clone_legacy_removes_clone_if_submodules_are_wrong(
    tmp_path: Path, temp_repo: TempRepoFixture, problem: str
) -> None:
    revision = temp_repo.init_commit
    if problem == "missing":
        revision = VALID_SHA
    else:
        ref = Ref(f"refs/heads/{revision}".encode())
        temp_repo.repo[ref] = temp_repo.head_commit.encode()
        temp_repo.repo.refs.set_symbolic_ref(HEADREF, ref)

    source = Repo.init(str(tmp_path / "source-repo"), mkdir=True)
    locked = commit_submodule(source, temp_repo.path.as_uri(), revision)

    target = tmp_path / "clone-test"
    with pytest.raises(PoetryRuntimeError, match="Failed to clone the submodules of"):
        Git._clone_legacy(
            Path(source.path).as_uri(), GitRefSpec(revision=locked), target
        )

    assert not target.exists()


@pytest.fixture(params=[False, True], ids=["dulwich", "system-git"])
def git_client(
    request: pytest.FixtureRequest,
    mocker: MockerFixture,
    allow_file_submodules: None,
) -> None:
    if request.param and shutil.which("git") is None:
        pytest.skip("This test requires git cli")
    mocker.patch.object(Git, "is_using_legacy_client", return_value=request.param)


@pytest.fixture
def repo_with_nested_submodule(tmp_path: Path, temp_repo: TempRepoFixture) -> Repo:
    """A repository with a submodule "sub" that has a submodule "sub" itself."""
    nested = Repo.init(str(tmp_path / "nested-repo"), mkdir=True)
    revision = commit_submodule(nested, temp_repo.path.as_uri(), temp_repo.init_commit)
    source = Repo.init(str(tmp_path / "source-repo"), mkdir=True)
    commit_submodule(source, Path(nested.path).as_uri(), revision)
    return source


@pytest.mark.skip_git_mock
@pytest.mark.usefixtures("git_client")
def test_clone_reuses_clone_with_valid_submodules(
    tmp_path: Path, repo_with_nested_submodule: Repo
) -> None:
    url = Path(repo_with_nested_submodule.path).as_uri()
    revision = Git.get_revision(repo_with_nested_submodule)
    source_root = tmp_path / "src"

    target = Path(Git.clone(url=url, source_root=source_root, revision=revision).path)
    # local changes must be kept
    changed_file = target / "sub" / "sub" / "foo"
    assert changed_file.is_file()
    changed_file.write_text("changed", encoding="utf-8")

    repo = Git.clone(url=url, source_root=source_root, revision=revision)

    assert Path(repo.path) == target
    assert changed_file.read_text(encoding="utf-8") == "changed"


@pytest.mark.skip_git_mock
@pytest.mark.usefixtures("git_client")
@pytest.mark.parametrize("problem", ["outdated", "missing", "broken"])
@pytest.mark.parametrize("path", ["sub", "sub/sub"])
def test_clone_does_not_reuse_clone_with_invalid_submodules(
    tmp_path: Path,
    temp_repo: TempRepoFixture,
    repo_with_nested_submodule: Repo,
    path: str,
    problem: str,
) -> None:
    url = Path(repo_with_nested_submodule.path).as_uri()
    revision = Git.get_revision(repo_with_nested_submodule)
    source_root = tmp_path / "src"

    target = Path(Git.clone(url=url, source_root=source_root, revision=revision).path)
    submodule_path = target / path
    submodule_revision = Git.get_revision(Git.as_repo(submodule_path))
    remove_directory(submodule_path, force=True)
    if problem == "outdated":
        # any other commit than the recorded one
        Git.clone(
            url=temp_repo.path.as_uri(),
            source_root=submodule_path.parent,
            name=submodule_path.name,
            revision=temp_repo.head_commit,
        )
        assert Git.get_revision(Git.as_repo(submodule_path)) != submodule_revision
    elif problem == "missing":
        submodule_path.mkdir()
    else:
        # repository without any commit
        Repo.init(str(submodule_path), mkdir=True)

    repo = Git.clone(url=url, source_root=source_root, revision=revision)

    assert Git.get_revision(repo) == revision
    assert Git.get_revision(Git.as_repo(submodule_path)) == submodule_revision
    assert (target / "sub" / "sub" / "foo").is_file()
    assert not (target / "sub" / "sub" / "third").exists()


@pytest.mark.skip_git_mock
@pytest.mark.usefixtures("git_client")
def test_clone_after_submodule_was_temporarily_unavailable(
    tmp_path: Path, temp_repo: TempRepoFixture, repo_with_nested_submodule: Repo
) -> None:
    url = Path(repo_with_nested_submodule.path).as_uri()
    revision = Git.get_revision(repo_with_nested_submodule)
    source_root = tmp_path / "src"

    git_dir = temp_repo.path / ".git"
    unavailable = temp_repo.path / "unavailable"
    git_dir.rename(unavailable)
    with pytest.raises((PoetryRuntimeError, NotGitRepository)):
        Git.clone(url=url, source_root=source_root, revision=revision)
    unavailable.rename(git_dir)

    repo = Git.clone(url=url, source_root=source_root, revision=revision)

    assert (Path(repo.path) / "sub" / "sub" / "foo").is_file()
