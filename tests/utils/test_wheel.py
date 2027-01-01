from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from packaging.tags import Tag
from poetry.core.constraints.version import parse_constraint

from poetry.utils.env import MockEnv
from poetry.utils.wheel import Wheel
from poetry.utils.wheel import filter_files_by_python


if TYPE_CHECKING:
    from poetry.core.packages.package import PackageFile


@pytest.mark.parametrize(
    ("filename", "supported_tags", "expected"),
    [
        ("demo-1.0.0-py3-none-any.whl", [Tag("py3", "none", "any")], True),
        ("demo-1.0.0-cp312-cp312-win_amd64.whl", [Tag("py3", "none", "any")], False),
        ("demo-1.0.0-py3-none-any.whl", [], False),
        (
            "demo-1.0.0-py3-none-any.whl",
            [Tag("cp310", "none", "any"), Tag("py3", "none", "any")],
            True,
        ),
    ],
)
def test_wheel_is_supported_by_environment(
    filename: str, supported_tags: list[Tag], expected: bool
) -> None:
    env = MockEnv(supported_tags=supported_tags)

    assert Wheel(filename).is_supported_by_environment(env) is expected


def test_env_supported_tags_set_is_cached() -> None:
    env = MockEnv(supported_tags=[Tag("py3", "none", "any")])

    assert env.supported_tags_set == set(env.supported_tags)
    assert env.supported_tags_set is env.supported_tags_set


@pytest.mark.parametrize(
    ("filename", "python", "expected"),
    [
        ("demo-1.0.0-py3-none-any.whl", ">=3.10", True),
        ("demo-1.0.0-py2.py3-none-any.whl", ">=3.10", True),
        ("demo-1.0.0-py2-none-any.whl", ">=3.10", False),
        ("demo-1.0.0-py2-none-any.whl", ">=2.7", True),
        # pyXY works with Python X.Y and later
        ("demo-1.0.0-py36-none-any.whl", ">=3.10", True),
        ("demo-1.0.0-py311-none-any.whl", ">=3.9,<3.11", False),
        # interpreter specific wheels only work with that minor version
        ("demo-1.0.0-cp38-cp38-manylinux_2_17_x86_64.whl", ">=3.10", False),
        ("demo-1.0.0-cp311-cp311-win_amd64.whl", ">=3.10", True),
        ("demo-1.0.0-cp311-cp311-win_amd64.whl", ">=3.10,<3.11", False),
        ("demo-1.0.0-cp310-none-any.whl", ">=3.11", False),
        ("demo-1.0.0-pp39-pypy39_pp73-win_amd64.whl", ">=3.10", False),
        ("demo-1.0.0-pp310-pypy310_pp73-win_amd64.whl", ">=3.10", True),
        # abi3 wheels work with that version and later
        ("demo-1.0.0-cp38-abi3-macosx_11_0_arm64.whl", ">=3.10", True),
        ("demo-1.0.0-cp312-abi3-macosx_11_0_arm64.whl", ">=3.10,<3.12", False),
        # tags that are not understood are kept
        ("demo-1.0.0-unknown-none-any.whl", ">=3.10", True),
    ],
)
def test_wheel_is_compatible_with_python(
    filename: str, python: str, expected: bool
) -> None:
    assert Wheel(filename).is_compatible_with_python(parse_constraint(python)) is (
        expected
    )


def test_filter_files_by_python() -> None:
    files: list[PackageFile] = [
        {"file": "demo-1.0.0.tar.gz", "hash": "sha256:1"},
        {"file": "demo-1.0.0-cp38-cp38-win_amd64.whl", "hash": "sha256:2"},
        {"file": "demo-1.0.0-cp311-cp311-win_amd64.whl", "hash": "sha256:3"},
    ]

    assert filter_files_by_python(files, parse_constraint(">=3.10")) == [
        files[0],
        files[2],
    ]


def test_filter_files_by_python_keeps_all_files_if_none_would_be_left() -> None:
    files: list[PackageFile] = [
        {"file": "demo-1.0.0-cp38-cp38-win_amd64.whl", "hash": "sha256:1"}
    ]

    assert filter_files_by_python(files, parse_constraint(">=3.10")) == files
