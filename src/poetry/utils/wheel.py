from __future__ import annotations

import logging
import re

from typing import TYPE_CHECKING

from packaging.tags import Tag
from poetry.core.constraints.version import Version
from poetry.core.constraints.version import VersionRange

from poetry.utils.patterns import wheel_file_re


if TYPE_CHECKING:
    from collections.abc import Sequence

    from poetry.core.constraints.version import VersionConstraint
    from poetry.core.packages.package import PackageFile

    from poetry.utils.env import Env


logger = logging.getLogger(__name__)


class InvalidWheelNameError(Exception):
    pass


class Wheel:
    def __init__(self, filename: str) -> None:
        wheel_info = wheel_file_re.match(filename)
        if not wheel_info:
            raise InvalidWheelNameError(f"{filename} is not a valid wheel filename.")

        self.filename = filename
        self.name = wheel_info.group("name").replace("_", "-")
        self.version = wheel_info.group("ver").replace("_", "-")
        self.build_tag = wheel_info.group("build")
        self.pyversions = wheel_info.group("pyver").split(".")
        self.abis = wheel_info.group("abi").split(".")
        self.plats = wheel_info.group("plat").split(".")

        self.tags = {
            Tag(x, y, z) for x in self.pyversions for y in self.abis for z in self.plats
        }

    def get_minimum_supported_index(self, tags: list[Tag]) -> int | None:
        indexes = [tags.index(t) for t in self.tags if t in tags]

        return min(indexes) if indexes else None

    def is_supported_by_environment(self, env: Env) -> bool:
        return not self.tags.isdisjoint(env.supported_tags_set)

    def is_compatible_with_python(self, python_constraint: VersionConstraint) -> bool:
        """
        Whether the wheel can be installed with at least one Python version
        allowed by the constraint.
        """
        return any(
            _python_versions_for_tag(tag).allows_any(python_constraint)
            for tag in self.tags
        )


_INTERPRETER_TAG_RE = re.compile(
    r"(?P<implementation>[a-z]+)(?P<major>\d)(?P<minor>\d*)"
)


def _python_versions_for_tag(tag: Tag) -> VersionConstraint:
    """
    The Python versions a wheel with this tag can be installed with,
    following the order of tags in ``packaging.tags``:

    - ``py3`` works with every Python 3, ``py38`` with Python 3.8 and later.
    - ``cp38-abi3`` works with CPython 3.8 and later.
    - Other version-specific tags, like ``cp38-cp38`` or ``cp38-none``,
      only work with that minor version.

    Tags that are not understood allow every version,
    so that no wheel that might be needed is dropped.
    """
    match = _INTERPRETER_TAG_RE.fullmatch(tag.interpreter)
    if not match:
        return VersionRange()

    major = int(match.group("major"))
    next_major = Version.from_parts(major + 1)
    if not match.group("minor"):
        return VersionRange(Version.from_parts(major), next_major, include_min=True)

    minor = int(match.group("minor"))
    version = Version.from_parts(major, minor)
    if match.group("implementation") == "py" or tag.abi == "abi3":
        return VersionRange(version, next_major, include_min=True)

    return VersionRange(version, Version.from_parts(major, minor + 1), include_min=True)


def filter_files_by_python(
    files: Sequence[PackageFile], python_constraint: VersionConstraint
) -> list[PackageFile]:
    """
    Drop the wheels that cannot be installed with any Python version
    allowed by the constraint. Other files are kept.

    If no file would be left, all files are kept.
    """
    result = []
    for file in files:
        try:
            wheel = Wheel(file["file"])
        except InvalidWheelNameError:
            result.append(file)
            continue
        if wheel.is_compatible_with_python(python_constraint):
            result.append(file)
    return result or list(files)
