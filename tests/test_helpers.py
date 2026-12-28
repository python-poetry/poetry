from __future__ import annotations

import os

from importlib import metadata
from typing import TYPE_CHECKING

import keyring
import pytest
import requests

from poetry.core.packages.package import Package
from poetry.core.packages.utils.link import Link
from poetry.core.version.markers import MarkerUnion
from poetry.core.version.markers import MultiMarker
from poetry.core.version.markers import parse_marker

from poetry.repositories.exceptions import PackageNotFoundError
from poetry.utils.password_manager import PoetryKeyring
from tests.helpers import MOCK_DEFAULT_GIT_REVISION
from tests.helpers import DummyLocker
from tests.helpers import DummyRepository
from tests.helpers import MockDulwichRepo
from tests.helpers import copy_path
from tests.helpers import flatten_dict
from tests.helpers import get_dependency
from tests.helpers import get_marker_structure
from tests.helpers import get_package
from tests.helpers import http_setup_redirect
from tests.helpers import isolated_environment
from tests.helpers import make_entry_point_from_plugin
from tests.helpers import mock_clone
from tests.helpers import mock_metadata_entry_points
from tests.helpers import pbs_installer_supported_arch
from tests.helpers import set_keyring_backend
from tests.helpers import switch_working_directory
from tests.helpers import with_working_directory


if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture
    from responses import RequestsMock


class TestGetPackage:
    def test_returns_package_with_name_and_version(self) -> None:
        package = get_package("foo", "1.0.0")
        assert isinstance(package, Package)
        assert package.name == "foo"
        assert package.version.text == "1.0.0"

    def test_returns_package_not_yanked_by_default(self) -> None:
        package = get_package("foo", "1.0.0")
        assert package.yanked is False

    def test_returns_yanked_package_with_string_reason(self) -> None:
        package = get_package("foo", "1.0.0", yanked="security issue")
        assert package.yanked is True

    def test_returns_yanked_package_with_bool(self) -> None:
        package = get_package("foo", "1.0.0", yanked=True)
        assert package.yanked is True


class TestGetDependency:
    def test_returns_dependency_with_wildcard_constraint(self) -> None:
        dep = get_dependency("foo")
        assert dep.name == "foo"
        assert str(dep.constraint) == "*"

    def test_returns_dependency_with_version_constraint(self) -> None:
        dep = get_dependency("foo", ">=1.0")
        assert dep.name == "foo"

    def test_returns_dependency_with_dict_constraint(self) -> None:
        dep = get_dependency("foo", {"version": ">=1.0", "python": "^3.10"})
        assert dep.name == "foo"

    def test_returns_optional_dependency(self) -> None:
        dep = get_dependency("foo", ">=1.0", optional=True)
        assert dep.is_optional()

    def test_returns_dependency_with_groups(self) -> None:
        dep = get_dependency("foo", ">=1.0", groups=["dev"])
        assert dep.in_extras == []
        assert "dev" in dep.groups

    def test_returns_dependency_allowing_prereleases(self) -> None:
        dep = get_dependency("foo", ">=1.0", allows_prereleases=True)
        assert dep.allows_prereleases()


class TestGetMarkerStructure:
    @pytest.mark.parametrize(
        ("marker1", "marker2"),
        [
            ("", ""),
            ("<empty>", "<empty>"),
            ("os_name == 'nt'", "os_name == 'nt'"),
            (
                "os_name == 'nt' and python_version < '3.9'",
                "python_version < '3.9' and os_name == 'nt'",
            ),
            (
                "os_name == 'nt' or python_version < '3.9'",
                "python_version < '3.9' or os_name == 'nt'",
            ),
            # same marker name (atomic markers)
            (
                "os_name != 'nt' and os_name != 'posix'",
                "os_name != 'posix' and os_name != 'nt'",
            ),
            (
                "os_name == 'nt' or os_name == 'posix'",
                "os_name == 'posix' or os_name == 'nt'",
            ),
            (
                "extra == 'a' and extra != 'b'",
                "extra != 'b' and extra == 'a'",
            ),
            # nested
            (
                "python_version < '3.9' and (os_name == 'nt' or extra == 'a')",
                "(extra == 'a' or os_name == 'nt') and python_version < '3.9'",
            ),
            (
                "python_version < '3.9' and os_name == 'nt' or extra == 'a'",
                "extra == 'a' or os_name == 'nt' and python_version < '3.9'",
            ),
            (
                "python_version < '3.9' and os_name != 'nt' and os_name != 'posix'",
                "os_name != 'posix' and python_version < '3.9' and os_name != 'nt'",
            ),
        ],
    )
    def test_same_structure(self, marker1: str, marker2: str) -> None:
        structure1 = get_marker_structure(parse_marker(marker1))
        structure2 = get_marker_structure(parse_marker(marker2))

        assert structure1 == structure2
        assert hash(structure1) == hash(structure2)

    @pytest.mark.parametrize(
        ("marker1", "marker2"),
        [
            ("", "<empty>"),
            ("", "os_name == 'nt'"),
            ("os_name == 'nt'", "os_name != 'nt'"),
            ("os_name == 'nt'", "sys_platform == 'nt'"),
            (
                "os_name == 'nt' and python_version < '3.9'",
                "os_name == 'nt' or python_version < '3.9'",
            ),
            (
                "os_name == 'nt' and python_version < '3.9'",
                "os_name == 'nt' and python_version < '3.9' and extra == 'a'",
            ),
            (
                "python_version < '3.9' and (os_name == 'nt' or extra == 'a')",
                "os_name == 'nt' and (python_version < '3.9' or extra == 'a')",
            ),
        ],
    )
    def test_different_structure(self, marker1: str, marker2: str) -> None:
        structure1 = get_marker_structure(parse_marker(marker1))
        structure2 = get_marker_structure(parse_marker(marker2))

        assert structure1 != structure2

    def test_different_structure_if_only_logically_equivalent(self) -> None:
        a = parse_marker("python_version < '3.9'")
        b = parse_marker("os_name == 'nt'")
        c = parse_marker("extra == 'a'")

        # Create the markers directly because parsing may simplify them.
        marker1 = MultiMarker(a, MarkerUnion(b, c))
        marker2 = MarkerUnion(MultiMarker(a, b), MultiMarker(a, c))

        assert get_marker_structure(marker1) != get_marker_structure(marker2)


class TestCopyPath:
    def test_copies_file(self, tmp_path: Path) -> None:
        source = tmp_path / "source.txt"
        source.write_text("hello", encoding="utf-8")
        dest = tmp_path / "dest.txt"

        copy_path(source, dest)

        assert dest.read_text(encoding="utf-8") == "hello"

    def test_overwrites_existing_file(self, tmp_path: Path) -> None:
        source = tmp_path / "source.txt"
        source.write_text("new content", encoding="utf-8")
        dest = tmp_path / "dest.txt"
        dest.write_text("old content", encoding="utf-8")

        copy_path(source, dest)

        assert dest.read_text(encoding="utf-8") == "new content"

    def test_copies_directory(self, tmp_path: Path) -> None:
        source = tmp_path / "source_dir"
        source.mkdir()
        (source / "file.txt").write_text("content", encoding="utf-8")
        dest = tmp_path / "dest_dir"

        copy_path(source, dest)

        assert dest.is_dir()
        assert (dest / "file.txt").read_text(encoding="utf-8") == "content"

    def test_overwrites_existing_directory(self, tmp_path: Path) -> None:
        source = tmp_path / "source_dir"
        source.mkdir()
        (source / "new_file.txt").write_text("new", encoding="utf-8")

        dest = tmp_path / "dest_dir"
        dest.mkdir()
        (dest / "old_file.txt").write_text("old", encoding="utf-8")

        copy_path(source, dest)

        assert dest.is_dir()
        assert (dest / "new_file.txt").read_text(encoding="utf-8") == "new"
        assert not (dest / "old_file.txt").exists()


class TestMockDulwichRepo:
    def test_stores_path_as_string(self, tmp_path: Path) -> None:
        p = tmp_path / "some" / "path"
        repo = MockDulwichRepo(p)
        assert repo.path == str(p)

    def test_stores_string_path(self, tmp_path: Path) -> None:
        p = str(tmp_path / "some" / "path")
        repo = MockDulwichRepo(p)
        assert repo.path == p

    def test_head_returns_mock_revision(self, tmp_path: Path) -> None:
        repo = MockDulwichRepo(str(tmp_path))
        assert repo.head() == MOCK_DEFAULT_GIT_REVISION.encode()

    def test_ignores_extra_kwargs(self, tmp_path: Path) -> None:
        p = tmp_path / "some" / "path"
        repo = MockDulwichRepo(p, extra="ignored")
        assert repo.path == str(p)


class TestMockClone:
    def test_clones_fixture_to_source_root(self, tmp_path: Path) -> None:
        url = "https://github.com/demo/demo.git"
        result = mock_clone(url, source_root=tmp_path)

        assert isinstance(result, MockDulwichRepo)
        dest = tmp_path / "demo"
        assert dest.is_dir()
        assert result.path == str(dest)

    def test_clones_fixture_with_nested_path(self, tmp_path: Path) -> None:
        url = "https://github.com/demo/subdirectories.git"
        result = mock_clone(url, source_root=tmp_path)

        assert isinstance(result, MockDulwichRepo)
        dest = tmp_path / "subdirectories"
        assert dest.is_dir()


class TestTestLocker:
    def test_is_not_locked_by_default(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})
        assert locker.is_locked() is False

    def test_locked_sets_locked_state(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})
        result = locker.locked()
        assert locker.is_locked() is True
        assert result is locker

    def test_locked_with_false(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})
        locker.locked()
        locker.locked(False)
        assert locker.is_locked() is False

    def test_is_fresh_always_returns_true(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})
        assert locker.is_fresh() is True

    def test_mock_lock_data_sets_data(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})
        data: dict[str, list[str] | dict[str, str]] = {
            "package": [],
            "metadata": {},
        }
        locker.mock_lock_data(data)
        assert locker.is_locked() is True
        assert locker.lock_data == data

    def test_write_lock_data_without_write_stores_in_memory(
        self, tmp_path: Path
    ) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})

        from tomlrt import Document

        data = Document()
        data["metadata"] = {"lock-version": "2.1"}
        locker._write_lock_data(data)

        assert locker._lock_data == data
        assert not lock_path.exists()

    def test_write_lock_data_with_write_persists_to_file(self, tmp_path: Path) -> None:
        lock_path = tmp_path / "poetry.lock"
        locker = DummyLocker(lock_path, {})
        locker.write()

        from tomlrt import Document

        data = Document()
        data["metadata"] = {"lock-version": "2.1"}
        locker._write_lock_data(data)

        assert lock_path.exists()
        assert locker.is_locked() is True


class TestTestRepository:
    def test_find_packages_returns_matching_packages(self) -> None:
        repo = DummyRepository("test")
        package = get_package("foo", "1.0.0")
        repo.add_package(package)

        dep = get_dependency("foo", ">=1.0")
        result = repo.find_packages(dep)
        assert len(result) == 1
        assert result[0].name == "foo"

    def test_find_packages_filters_by_version_constraint(self) -> None:
        repo = DummyRepository("test")
        repo.add_package(get_package("foo", "1.0.0"))
        repo.add_package(get_package("foo", "1.1.0"))
        repo.add_package(get_package("foo", "2.0.0"))

        dep = get_dependency("foo", ">=1.0,<2.0")
        result = repo.find_packages(dep)
        versions = sorted(p.version.text for p in result)
        assert versions == ["1.0.0", "1.1.0"]

    def test_find_packages_raises_when_not_found(self) -> None:
        repo = DummyRepository("test")

        dep = get_dependency("nonexistent", ">=1.0")
        with pytest.raises(PackageNotFoundError, match="nonexistent"):
            repo.find_packages(dep)

    def test_find_links_for_package_returns_wheel_link(self) -> None:
        repo = DummyRepository("test")
        package = get_package("my-package", "1.2.3")

        links = repo.find_links_for_package(package)
        assert len(links) == 1
        assert isinstance(links[0], Link)
        assert "my_package-1.2.3-py2.py3-none-any.whl" in str(links[0])


class TestIsolatedEnvironment:
    def test_restores_original_environ(self) -> None:
        original_environ = dict(os.environ)
        with isolated_environment():
            os.environ["TEST_VAR"] = "test"
        assert os.environ == original_environ

    def test_restores_environ_on_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_VAR", "original")
        with (
            pytest.raises(RuntimeError, match="boom"),
            isolated_environment({"TEST_VAR": "temporary"}),
        ):
            raise RuntimeError("boom")

        assert os.environ["TEST_VAR"] == "original"

    @pytest.mark.parametrize("clear", [False, True])
    def test_restores_environ_on_setup_error(
        self, mocker: MockerFixture, clear: bool
    ) -> None:
        mocker.patch.dict(os.environ)
        original_environ = dict(os.environ)
        environ = {"TEST_VAR": "temporary", "INVALID_VAR": "\0"}

        with (
            pytest.raises(ValueError, match="embedded null"),
            isolated_environment(environ, clear=clear),
        ):
            pytest.fail("The context body should not run")

        assert os.environ == original_environ

    def test_clears_environ(self) -> None:
        os.environ["TEST_VAR"] = "test"
        with isolated_environment(clear=True):
            assert "TEST_VAR" not in os.environ
        assert "TEST_VAR" in os.environ

    def test_updates_environ(self) -> None:
        with isolated_environment(environ={"NEW_VAR": "new_value"}):
            assert os.environ["NEW_VAR"] == "new_value"
        assert "NEW_VAR" not in os.environ

    def test_clears_and_updates_environ(self) -> None:
        os.environ["EXISTING_VAR"] = "existing"
        with isolated_environment(environ={"INJECTED_VAR": "injected"}, clear=True):
            assert "EXISTING_VAR" not in os.environ
            assert os.environ["INJECTED_VAR"] == "injected"
        assert os.environ.get("EXISTING_VAR") == "existing"
        assert "INJECTED_VAR" not in os.environ


class TestMakeEntryPointFromPlugin:
    def test_creates_entry_point_without_dist(self) -> None:
        class FakePlugin:
            group = "poetry.plugin"
            __module__ = "my_plugin.plugin"

        ep = make_entry_point_from_plugin("test-plugin", FakePlugin)

        assert ep.name == "test-plugin"
        assert ep.group == "poetry.plugin"
        assert ep.value == "my_plugin.plugin:FakePlugin"
        assert ep.dist is None

    def test_creates_entry_point_without_group_attr(self) -> None:
        class NoGroupPlugin:
            __module__ = "my_plugin.plugin"

        ep = make_entry_point_from_plugin("test-plugin", NoGroupPlugin)

        assert ep.name == "test-plugin"
        assert ep.group is None
        assert ep.value == "my_plugin.plugin:NoGroupPlugin"

    def test_creates_entry_point_with_dist(self, tmp_path: Path) -> None:
        class FakePlugin:
            group = "poetry.plugin"
            __module__ = "my_plugin.plugin"

        dist = metadata.Distribution.at(tmp_path)

        ep = make_entry_point_from_plugin("test-plugin", FakePlugin, dist=dist)

        assert ep.name == "test-plugin"
        assert ep.group == "poetry.plugin"
        assert ep.value == "my_plugin.plugin:FakePlugin"
        assert ep.dist is dist


class TestMockMetadataEntryPoints:
    def test_patches_entry_points(self, mocker: MockerFixture) -> None:
        class FakePlugin:
            group = "poetry.plugin"
            __module__ = "my_plugin"
            __name__ = "FakePlugin"

        mock_metadata_entry_points(mocker, FakePlugin, name="my-plugin")

        eps = metadata.entry_points(group="poetry.plugin")
        assert len(eps) == 1
        assert eps[0].name == "my-plugin"

    def test_returns_empty_for_different_group(self, mocker: MockerFixture) -> None:
        class FakePlugin:
            group = "poetry.plugin"
            __module__ = "my_plugin"
            __name__ = "FakePlugin"

        mock_metadata_entry_points(mocker, FakePlugin)

        eps = metadata.entry_points(group="some.other.group")
        assert len(eps) == 0


class TestFlattenDict:
    def test_flattens_nested_dict(self) -> None:
        orig_dict = {
            "a": 1,
            "b": 2,
            "c": {
                "x": 8,
                "y": 9,
            },
        }

        flattened_dict = {
            "a": 1,
            "b": 2,
            "c:x": 8,
            "c:y": 9,
        }

        assert flattened_dict == flatten_dict(orig_dict, delimiter=":")

    def test_flattens_with_default_delimiter(self) -> None:
        orig_dict = {"a": {"b": 1}}
        assert flatten_dict(orig_dict) == {"a.b": 1}

    def test_flattens_deeply_nested_dict(self) -> None:
        orig_dict = {"a": {"b": {"c": {"d": 42}}}}
        assert flatten_dict(orig_dict) == {"a.b.c.d": 42}

    def test_returns_flat_dict_unchanged(self) -> None:
        orig_dict = {"a": 1, "b": 2}
        assert flatten_dict(orig_dict) == {"a": 1, "b": 2}

    def test_handles_empty_dict(self) -> None:
        assert flatten_dict({}) == {}


class TestHttpSetupRedirect:
    def test_redirects_to_original_url(self, http: RequestsMock) -> None:
        http_setup_redirect(http, "GET")

        response = requests.get(
            "https://redirect.example.com/files/demo.whl?download=1",
            allow_redirects=False,
        )

        assert response.status_code == 301
        assert (
            response.headers["Location"]
            == "https://example.com/files/demo.whl?download=1"
        )

    def test_uses_custom_status_code(self, http: RequestsMock) -> None:
        http_setup_redirect(http, "GET", status_code=307)

        response = requests.get(
            "https://redirect.example.com/files/demo.whl",
            allow_redirects=False,
        )

        assert response.status_code == 307
        assert response.headers["Location"] == "https://example.com/files/demo.whl"

    def test_only_registers_requested_methods(self, http: RequestsMock) -> None:
        http_setup_redirect(http, "GET")

        with pytest.raises(requests.exceptions.ConnectionError):
            requests.post("https://redirect.example.com/files/demo.whl")


class TestSwitchWorkingDirectory:
    @pytest.mark.parametrize("remove", [False, True])
    @pytest.mark.parametrize("raise_error", [False, True])
    def test_changes_restores_and_removes(
        self, tmp_path: Path, remove: bool, raise_error: bool
    ) -> None:
        original_cwd = os.getcwd()
        temp_dir = tmp_path / f"temp-working-dir-{remove}-{raise_error}"
        temp_dir.mkdir()

        if raise_error:
            with (
                pytest.raises(RuntimeError),
                switch_working_directory(temp_dir, remove=remove),
            ):
                assert os.getcwd() == str(temp_dir)
                raise RuntimeError("boom")
        else:
            with switch_working_directory(temp_dir, remove=remove):
                assert os.getcwd() == str(temp_dir)

        assert os.getcwd() == original_cwd
        assert temp_dir.exists() is (not remove)


class TestWithWorkingDirectory:
    def test_without_copy(self, tmp_path: Path) -> None:
        source = tmp_path / "source_dir"
        source.mkdir()
        (source / "file.txt").write_text("content", encoding="utf-8")

        original_cwd = os.getcwd()
        with with_working_directory(source) as path:
            assert os.getcwd() == str(source)
            assert path == source
            assert (path / "file.txt").read_text(encoding="utf-8") == "content"

        assert os.getcwd() == original_cwd
        assert source.exists()

    def test_with_copy(self, tmp_path: Path) -> None:
        source = tmp_path / "source_dir"
        source.mkdir()
        (source / "file.txt").write_text("content", encoding="utf-8")

        target = tmp_path / "target_dir"
        original_cwd = os.getcwd()

        with with_working_directory(source, target=target) as path:
            assert os.getcwd() == str(target)
            assert path == target
            assert (path / "file.txt").read_text(encoding="utf-8") == "content"

        assert os.getcwd() == original_cwd
        # target should be removed after context manager exits
        assert not target.exists()
        # source should remain untouched
        assert source.exists()


class TestSetKeyringBackend:
    def test_sets_keyring_backend_and_clears_cache(self) -> None:
        from jaraco.classes import properties
        from keyring.backend import KeyringBackend

        class DummyBackend(KeyringBackend):
            def __init__(self) -> None:
                pass

            @properties.classproperty
            def priority(self) -> float:
                return 42

            def get_password(self, service: str, username: str) -> str | None:
                return None

            def set_password(self, service: str, username: str, password: str) -> None:
                pass

            def delete_password(self, service: str, username: str) -> None:
                pass

        # Save original keyring state so we can restore it
        original_backend = keyring.get_keyring()

        try:
            backend = DummyBackend()

            # Populate the cache before calling set_keyring_backend
            PoetryKeyring.is_available()
            cache_before = PoetryKeyring.is_available.cache_info()
            assert cache_before.currsize > 0, "Cache should be populated"

            set_keyring_backend(backend)

            # Verify the global backend was set
            assert keyring.get_keyring() is backend

            # Verify the cache was cleared by set_keyring_backend
            cache_after_clear = PoetryKeyring.is_available.cache_info()
            assert cache_after_clear.currsize == 0, (
                "Cache should be empty after set_keyring_backend"
            )

            # Verify cache is recomputed on the next call
            PoetryKeyring.is_available()
            cache_recomputed = PoetryKeyring.is_available.cache_info()
            assert cache_recomputed.misses > 0, (
                "Cache should have a miss after recomputation"
            )
            assert cache_recomputed.currsize > 0, (
                "Cache should be repopulated after calling is_available"
            )
        finally:
            # Restore original keyring state to avoid leaking into other tests
            PoetryKeyring.is_available.cache_clear()
            keyring.set_keyring(original_backend)


class TestPbsInstallerSupportedArch:
    @pytest.mark.parametrize(
        "arch",
        ["arm64", "aarch64", "amd64", "x86_64", "i686", "x86"],
    )
    def test_supported_architectures(self, arch: str) -> None:
        assert pbs_installer_supported_arch(arch) is True

    @pytest.mark.parametrize(
        "arch",
        ["ARM64", "AARCH64", "AMD64", "X86_64"],
    )
    def test_case_insensitive(self, arch: str) -> None:
        assert pbs_installer_supported_arch(arch) is True

    @pytest.mark.parametrize(
        "arch",
        ["mips", "riscv64", "sparc", "ppc64le", "s390x", ""],
    )
    def test_unsupported_architectures(self, arch: str) -> None:
        assert pbs_installer_supported_arch(arch) is False
