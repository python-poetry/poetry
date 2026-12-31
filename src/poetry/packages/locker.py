from __future__ import annotations

import json
import logging
import os
import re
import tomllib
import warnings

from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import cast

from packaging.utils import canonicalize_name
from poetry.core.constraints.version import Version
from poetry.core.constraints.version import parse_constraint
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.package import Package
from poetry.core.version.exceptions import InvalidVersionError
from poetry.core.version.markers import SingleMarker
from poetry.core.version.markers import parse_marker
from poetry.core.version.requirements import InvalidRequirementError
from tomlrt import AoT
from tomlrt import Array
from tomlrt import Document
from tomlrt import Table

from poetry.__version__ import __version__
from poetry.packages.transitive_package_info import TransitivePackageInfo
from poetry.packages.transitive_package_info import group_sort_key
from poetry.toml.file import TOMLFile


if TYPE_CHECKING:
    from collections.abc import Iterator

    from packaging.utils import NormalizedName
    from poetry.core.packages.directory_dependency import DirectoryDependency
    from poetry.core.packages.file_dependency import FileDependency
    from poetry.core.packages.url_dependency import URLDependency
    from poetry.core.packages.vcs_dependency import VCSDependency

    from poetry.repositories.lockfile_repository import LockfileRepository

logger = logging.getLogger(__name__)
_GENERATED_IDENTIFIER = "@" + "generated"
GENERATED_COMMENT = (
    f"This file is automatically {_GENERATED_IDENTIFIER} by Poetry"
    f" {__version__} and should not be changed by hand."
)


class LockfileConflictError(RuntimeError):
    def __init__(self, sides: tuple[str, str]) -> None:
        super().__init__(
            "The lock file has unresolved merge conflicts. "
            "Resolve any conflicts in pyproject.toml and run `poetry lock`."
        )
        self.sides = sides


def _split_merge_conflicts(content: str) -> tuple[str, str] | None:
    """Reconstruct both sides, discarding any diff3 merge bases."""
    ours: list[str] = []
    theirs: list[str] = []
    # Recursive merges can put another conflict inside the merge base.
    stack: list[tuple[str, int]] = []
    found = False
    for line in content.split("\n"):
        marker = re.fullmatch(
            r"(<{7,}|\|{7,}|>{7,})(?: .*)?|(={7,})", line.removesuffix("\r")
        )
        if not marker:
            match stack:
                case []:
                    ours.append(line)
                    theirs.append(line)
                case [("ours", _)]:
                    ours.append(line)
                case [("theirs", _)]:
                    theirs.append(line)
            continue

        token = marker[1] or marker[2]
        size = len(token)
        if token[0] == "<" and (not stack or stack[-1][0] == "base"):
            stack.append(("ours", size))
            continue
        if not stack or stack[-1][1] != size:
            return None
        match stack[-1][0], token[0]:
            case "ours", "|":
                stack[-1] = ("base", size)
            case (("ours" | "base"), "="):
                stack[-1] = ("theirs", size)
            case "theirs", ">":
                stack.pop()
                found = True
            case _:
                return None

    if stack or not found:
        return None
    return "\n".join(ours), "\n".join(theirs)


class Locker:
    _VERSION = "2.1"
    _READ_VERSION_RANGE = ">=1,<3"

    _legacy_keys: ClassVar[list[str]] = [
        "dependencies",
        "source",
        "extras",
        "dev-dependencies",
    ]
    _relevant_keys: ClassVar[list[str]] = [*_legacy_keys, "group"]
    _relevant_project_keys: ClassVar[list[str]] = [
        "requires-python",
        "dependencies",
        "optional-dependencies",
    ]

    def __init__(self, lock: Path, pyproject_data: dict[str, Any]) -> None:
        self._lock = lock
        self._pyproject_data = pyproject_data
        self._lock_data: dict[str, Any] | None = None
        self._content_hash = self._get_content_hash()

    @property
    def lock(self) -> Path:
        return self._lock

    @property
    def lock_data(self) -> dict[str, Any]:
        if self._lock_data is None:
            self._lock_data = self._get_lock_data()

        return self._lock_data

    def is_locked(self) -> bool:
        """
        Checks whether the locker has been locked (lockfile found).
        """
        return self._lock.exists()

    def is_fresh(self) -> bool:
        """
        Checks whether the lock file is still up to date with the current hash.
        """
        lock = self._read_lock_file()
        metadata = lock.get("metadata", {})

        if "content-hash" in metadata:
            fresh: bool = self._content_hash == metadata["content-hash"]
            if not fresh:
                with self.lock.open("r", encoding="utf-8") as f:
                    generated_comment = f.readline()
                if m := re.search("Poetry ([^ ]+)", generated_comment):
                    try:
                        version = Version.parse(m.group(1))
                    except InvalidVersionError:
                        pass
                    else:
                        if version < Version.parse("2.3.0"):
                            # Before Poetry 2.3.0, the content hash did not include
                            # dependency groups, so we need to recompute it without
                            # them for comparison.
                            old_content_hash = self._get_content_hash(
                                with_dependency_groups=False
                            )
                            fresh = old_content_hash == metadata["content-hash"]
            return fresh

        return False

    def is_locked_groups_and_markers(self) -> bool:
        if not self.is_locked():
            return False

        version = Version.parse(self.lock_data["metadata"]["lock-version"])
        return version >= Version.parse("2.1")

    def set_pyproject_data(self, pyproject_data: dict[str, Any]) -> None:
        self._pyproject_data = pyproject_data
        self._content_hash = self._get_content_hash()

    def set_local_config(self, local_config: dict[str, Any]) -> None:
        warnings.warn(
            "Locker.set_local_config() is deprecated and will be removed in a future"
            " release. Use Locker.set_pyproject_data() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self._pyproject_data.setdefault("tool", {})["poetry"] = local_config
        self._content_hash = self._get_content_hash()

    def locked_repository(self) -> LockfileRepository:
        """
        Searches and returns a repository of locked packages.
        """
        from poetry.repositories.lockfile_repository import LockfileRepository

        repository = LockfileRepository()

        if not self.is_locked():
            return repository

        locked_packages = cast("list[dict[str, Any]]", self.lock_data["package"])

        if not locked_packages:
            return repository

        for info in locked_packages:
            repository.add_package(
                self._get_locked_package(info, self.lock_data["metadata"])
            )

        return repository

    def locked_packages_from_conflict(
        self, conflict: LockfileConflictError
    ) -> Iterator[Package]:
        """Return preferences for a new solve, never an installable repository."""
        try:
            ours, theirs = (tomllib.loads(side) for side in conflict.sides)
        except tomllib.TOMLDecodeError as e:
            raise RuntimeError(f"Unable to read the lock file ({e}).")

        for side in (ours, theirs):
            self._validate_lock_data(side)
            if "package" not in side:
                raise RuntimeError(
                    "Unable to read the lock file (missing package list)."
                )

        for side, other in ((ours, theirs), (theirs, ours)):
            for info in side["package"]:
                package = self._get_locked_package(info, side["metadata"])
                # Index metadata is fetched again by the solver. Direct origins
                # reuse the entire locked entry, so both sides must agree on it.
                if package.is_direct_origin() and (
                    "files" not in info or info not in other["package"]
                ):
                    continue
                yield package

    def locked_packages(self) -> dict[Package, TransitivePackageInfo]:
        if not self.is_locked_groups_and_markers():
            raise RuntimeError(
                "This method should not be called if the lock file"
                " is not at least version 2.1."
            )

        locked_packages: dict[Package, TransitivePackageInfo] = {}

        locked_package_info = cast("list[dict[str, Any]]", self.lock_data["package"])

        for info in locked_package_info:
            package = self._get_locked_package(
                info, self.lock_data["metadata"], with_dependencies=False
            )
            groups = set(info["groups"])
            locked_marker = info.get("markers", "*")
            if isinstance(locked_marker, str):
                markers = {
                    canonicalize_name(group): parse_marker(locked_marker)
                    for group in groups
                }
            else:
                markers = {
                    canonicalize_name(group): parse_marker(
                        locked_marker.get(group, "*")
                    )
                    for group in groups
                }
            locked_packages[package] = TransitivePackageInfo(
                0, {canonicalize_name(g) for g in groups}, markers
            )

        return locked_packages

    def set_lock_data(
        self, root: Package, packages: dict[Package, TransitivePackageInfo]
    ) -> bool:
        """Store lock data and eventually persist to the lock file"""
        lock = self._compute_lock_data(root, packages)

        if self._should_write(lock):
            self._write_lock_data(lock)
            return True

        return False

    def _compute_lock_data(
        self, root: Package, packages: dict[Package, TransitivePackageInfo]
    ) -> Document:
        package_specs = self._lock_packages(packages)
        # Retrieving hashes
        for package in package_specs:
            file_entries = [
                Table.inline(dict(sorted(f.items()))) for f in package["files"]
            ]
            package["files"] = Array(file_entries, multiline=bool(file_entries))

        lock = Document()
        lock.preamble = (GENERATED_COMMENT,)
        lock["package"] = AoT(package_specs)

        if root.extras:
            lock["extras"] = Table.section(
                {
                    extra: sorted(dep.pretty_name for dep in deps)
                    for extra, deps in sorted(root.extras.items())
                }
            )

        lock["metadata"] = Table.section(
            {
                "lock-version": self._VERSION,
                "python-versions": root.python_versions,
                "content-hash": self._content_hash,
            }
        )

        return lock

    def _should_write(self, lock: Document) -> bool:
        # if lock file exists: compare with existing lock data
        do_write = True
        if self.is_locked():
            try:
                lock_data = self.lock_data
            except RuntimeError:
                # incompatible, invalid or no lock file
                pass
            else:
                do_write = lock != lock_data
        return do_write

    def _write_lock_data(self, data: Document) -> None:
        if self.lock.exists():
            # The following code is roughly equivalent to
            # • lockfile = TOMLFile(self.lock)
            # • lockfile.read()
            # • lockfile.write(data)
            # However, lockfile.read() takes more than half a second even
            # for a modestly sized project like Poetry itself and the only reason
            # for reading the lockfile is to determine the line endings. Thus,
            # we do that part for ourselves here, which only takes about 10 ms.

            # get original line endings
            with open(self.lock, encoding="utf-8", newline="") as f:
                line = f.readline()
            linesep = "\r\n" if line.endswith("\r\n") else "\n"

            # enforce original line endings
            content = data.render()
            if linesep == "\n":
                content = content.replace("\r\n", "\n")
            elif linesep == "\r\n":
                content = re.sub(r"(?<!\r)\n", "\r\n", content)
            with open(self.lock, "w", encoding="utf-8", newline="") as f:
                f.write(content)

        else:
            lockfile = TOMLFile(self.lock)
            lockfile.write(data)

        self._lock_data = None

    def _get_content_hash(self, *, with_dependency_groups: bool = True) -> str:
        """
        Returns the sha256 hash of the sorted content of the pyproject file.
        """
        project_content = self._pyproject_data.get("project", {})
        group_content = (
            self._pyproject_data.get("dependency-groups", {})
            if with_dependency_groups
            else {}
        )
        tool_poetry_content = self._pyproject_data.get("tool", {}).get("poetry", {})

        relevant_project_content = {}
        for key in self._relevant_project_keys:
            data = project_content.get(key)
            if data is not None:
                relevant_project_content[key] = data

        relevant_poetry_content = {}
        for key in self._relevant_keys:
            data = tool_poetry_content.get(key)

            if data is None and (
                # Special handling for legacy keys is just for backwards compatibility,
                # and thereby not required if there is relevant content in [project]
                # or [dependency-groups].
                key not in self._legacy_keys
                or relevant_project_content
                or group_content
            ):
                continue

            relevant_poetry_content[key] = data

        relevant_content = {}
        if relevant_project_content:
            relevant_content["project"] = relevant_project_content
        if group_content:
            # For backwards compatibility, we must not add dependency-groups
            # if it is empty.
            relevant_content["dependency-groups"] = group_content

        if relevant_content:
            relevant_content["tool"] = {"poetry": relevant_poetry_content}
        else:
            # For backwards compatibility, we have to put the relevant content
            # of the [tool.poetry] section at top level!
            relevant_content = relevant_poetry_content

        return sha256(json.dumps(relevant_content, sort_keys=True).encode()).hexdigest()

    def _read_lock_file(self) -> dict[str, Any]:
        with self.lock.open("rb") as f:
            try:
                return tomllib.load(f)
            except tomllib.TOMLDecodeError:
                f.seek(0)
                if sides := _split_merge_conflicts(f.read().decode("utf-8")):
                    raise LockfileConflictError(sides) from None
                raise

    def _get_lock_data(self) -> dict[str, Any]:
        if not self.lock.exists():
            raise RuntimeError("No lockfile found. Unable to read locked packages")

        try:
            lock_data = self._read_lock_file()
        except tomllib.TOMLDecodeError as e:
            raise RuntimeError(f"Unable to read the lock file ({e}).")

        self._validate_lock_data(lock_data)
        return lock_data

    def _validate_lock_data(self, lock_data: dict[str, Any]) -> None:
        # if the lockfile doesn't contain a metadata section at all,
        # it probably needs to be rebuilt completely
        if "metadata" not in lock_data:
            raise RuntimeError(
                "The lock file does not have a metadata entry.\n"
                "Regenerate the lock file with the `poetry lock` command."
            )

        metadata = lock_data["metadata"]
        if "lock-version" not in metadata:
            raise RuntimeError(
                "The lock file is not compatible with the current version of Poetry.\n"
                "Regenerate the lock file with the `poetry lock` command."
            )
        lock_version = Version.parse(metadata["lock-version"])
        current_version = Version.parse(self._VERSION)
        accepted_versions = parse_constraint(self._READ_VERSION_RANGE)
        lock_version_allowed = accepted_versions.allows(lock_version)
        if lock_version_allowed and current_version < lock_version:
            logger.warning(
                "The lock file might not be compatible with the current version of"
                " Poetry.\nUpgrade Poetry to ensure the lock file is read properly or,"
                " alternatively, regenerate the lock file with the `poetry lock`"
                " command."
            )
        elif not lock_version_allowed:
            raise RuntimeError(
                "The lock file is not compatible with the current version of Poetry.\n"
                "Upgrade Poetry to be able to read the lock file or, alternatively, "
                "regenerate the lock file with the `poetry lock` command."
            )

    def _get_locked_package(
        self,
        info: dict[str, Any],
        metadata: dict[str, Any],
        with_dependencies: bool = True,
    ) -> Package:
        source = info.get("source", {})
        source_type = source.get("type")
        url = source.get("url")
        if source_type in ["directory", "file"]:
            url = self.lock.parent.joinpath(url).resolve().as_posix()

        name = info["name"]
        package = Package(
            name,
            info["version"],
            source_type=source_type,
            source_url=url,
            source_reference=source.get("reference"),
            source_resolved_reference=source.get("resolved_reference"),
            source_subdirectory=source.get("subdirectory"),
        )
        package.description = info.get("description", "")
        package.optional = info["optional"]

        # Storing of package files and hashes has been through a few generations in
        # the lockfile, we can read all supported ones:
        #
        # - latest and preferred is that this is read per package, from
        #   package.files (lock file version 2.0 and later)
        # - before that, hashes were stored alongside filenames in metadata.files
        #
        # (Hashes without filenames in metadata.hashes were only used by lock files
        # without a lock-version, which are not supported anymore.)
        package_files = info.get("files")
        if package_files is not None:
            package.files = package_files
        elif source_type in {"git", "directory", "url"}:
            package.files = []
        else:
            files = metadata["files"][name]
            if source_type == "file":
                filename = Path(url).name
                package.files = [item for item in files if item["file"] == filename]
            else:
                # Strictly speaking, this is not correct, but we have no chance
                # to always determine which are the correct files because the
                # lockfile doesn't keep track which files belong to which package.
                package.files = files

        package.python_versions = info["python-versions"]

        if "develop" in info:
            package.develop = info["develop"]

        if with_dependencies:
            from poetry.factory import Factory

            package_extras: dict[NormalizedName, list[Dependency]] = {}
            extras = info.get("extras", {})
            if extras:
                for name, deps in extras.items():
                    name = canonicalize_name(name)
                    package_extras[name] = []
                    extra_marker = SingleMarker("extra", name)

                    for dep in deps:
                        try:
                            dependency = Dependency.create_from_pep_508(dep)
                        except InvalidRequirementError:
                            # handle lock files with invalid PEP 508
                            m = re.match(r"^(.+?)(?:\[(.+?)])?(?:\s+\((.+)\))?$", dep)
                            if not m:
                                raise
                            dep_name = m.group(1)
                            extras = m.group(2) or ""
                            constraint = m.group(3) or "*"
                            dependency = Dependency(
                                dep_name, constraint, extras=extras.split(",")
                            )
                        # The extras table omits the extra marker. Restore it so
                        # requirements recovered from this table remain optional.
                        dependency.marker = dependency.marker.intersect(extra_marker)
                        package_extras[name].append(dependency)

            package.extras = package_extras

            for dep_name, constraint in info.get("dependencies", {}).items():
                root_dir = self.lock.parent
                if package.source_type == "directory":
                    # root dir should be the source of the package relative to the lock
                    # path
                    assert package.source_url is not None
                    root_dir = Path(package.source_url)

                if isinstance(constraint, list):
                    for c in constraint:
                        package.add_dependency(
                            Factory.create_dependency(dep_name, c, root_dir=root_dir)
                        )

                    continue

                package.add_dependency(
                    Factory.create_dependency(dep_name, constraint, root_dir=root_dir)
                )

        return package

    def _lock_packages(
        self, packages: dict[Package, TransitivePackageInfo]
    ) -> list[dict[str, Any]]:
        locked = []

        for package in sorted(
            packages,
            key=lambda x: (
                x.name,
                x.version,
                x.source_type or "",
                x.source_url or "",
                x.source_subdirectory or "",
                x.source_reference or "",
                x.source_resolved_reference or "",
            ),
        ):
            spec = self._dump_package(package, packages[package])

            locked.append(spec)

        return locked

    def _dump_package(
        self, package: Package, transitive_info: TransitivePackageInfo
    ) -> dict[str, Any]:
        dependencies: dict[str, list[Any]] = {}
        for dependency in sorted(
            package.requires,
            key=lambda d: (
                d.name,
                str(d.marker) if not d.marker.is_any() else "",
            ),
        ):
            dependencies.setdefault(dependency.pretty_name, [])

            constraint = Table.inline()

            if dependency.is_directory():
                dependency = cast("DirectoryDependency", dependency)
                constraint["path"] = dependency.path.as_posix()

                if dependency.develop:
                    constraint["develop"] = True

            elif dependency.is_file():
                dependency = cast("FileDependency", dependency)
                constraint["path"] = dependency.path.as_posix()

            elif dependency.is_url():
                dependency = cast("URLDependency", dependency)
                constraint["url"] = dependency.url

            elif dependency.is_vcs():
                dependency = cast("VCSDependency", dependency)
                constraint[dependency.vcs] = dependency.source

                if dependency.branch:
                    constraint["branch"] = dependency.branch
                elif dependency.tag:
                    constraint["tag"] = dependency.tag
                elif dependency.rev:
                    constraint["rev"] = dependency.rev

                if dependency.directory:
                    constraint["subdirectory"] = dependency.directory

            else:
                constraint["version"] = str(dependency.pretty_constraint)

            if dependency.extras:
                constraint["extras"] = sorted(dependency.extras)

            if dependency.is_optional():
                constraint["optional"] = True

            if not dependency.marker.is_any():
                constraint["markers"] = str(dependency.marker)

            dependencies[dependency.pretty_name].append(constraint)

        # All the constraints should have the same type,
        # but we want to simplify them if it's possible
        for dependency_name, constraints in dependencies.items():
            if all(
                len(constraint) == 1 and "version" in constraint
                for constraint in constraints
            ):
                dependencies[dependency_name] = [
                    constraint["version"] for constraint in constraints
                ]

        data: dict[str, Any] = {
            "name": package.pretty_name,
            "version": package.pretty_version,
            "description": package.description or "",
            "optional": package.optional,
            "python-versions": package.python_versions,
            "groups": sorted(transitive_info.groups, key=group_sort_key),
        }
        if transitive_info.markers:
            if len(markers := set(transitive_info.markers.values())) == 1:
                if not (marker := next(iter(markers))).is_any():
                    data["markers"] = str(marker)
            else:
                data["markers"] = Table.inline()
                for group, marker in sorted(
                    transitive_info.markers.items(),
                    key=lambda x: group_sort_key(x[0]),
                ):
                    if not marker.is_any():
                        data["markers"][group] = str(marker)
        data["files"] = sorted(
            [
                {k: v for k, v in f.items() if k in {"file", "hash"}}
                for f in package.files
            ],
            key=lambda x: x["file"],
        )

        if dependencies:
            data["dependencies"] = Table.section()
            for dep_name, constraints in dependencies.items():
                if len(constraints) == 1:
                    data["dependencies"][dep_name] = constraints[0]
                else:
                    data["dependencies"][dep_name] = Array(constraints, multiline=True)

        if package.extras:
            data["extras"] = Table.section(
                {
                    name: sorted(dep.to_pep_508(with_extras=False) for dep in deps)
                    for name, deps in sorted(package.extras.items())
                }
            )

        if package.source_url:
            url = package.source_url
            if package.source_type in ["file", "directory"]:
                # The lock file should only store paths relative to the root project
                url = Path(
                    os.path.relpath(
                        Path(url).resolve(),
                        Path(self.lock.parent).resolve(),
                    )
                ).as_posix()

            data["source"] = Table.section()

            if package.source_type:
                data["source"]["type"] = package.source_type

            data["source"]["url"] = url

            if package.source_reference:
                data["source"]["reference"] = package.source_reference

            if package.source_resolved_reference:
                data["source"]["resolved_reference"] = package.source_resolved_reference

            if package.source_subdirectory:
                data["source"]["subdirectory"] = package.source_subdirectory

            if package.source_type in ["directory", "git"]:
                data["develop"] = package.develop

        return data
