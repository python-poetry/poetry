from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from poetry.core.packages.package import Package

from poetry.factory import Factory
from poetry.utils.extras import get_extra_package_names


if TYPE_CHECKING:
    from packaging.utils import NormalizedName

_PACKAGE_FOO = Package("foo", "0.1.0")
_PACKAGE_SPAM = Package("spam", "0.2.0")
_PACKAGE_BAR = Package("bar", "0.3.0")
_PACKAGE_BAR.add_dependency(Factory.create_dependency("foo", "*"))

# recursive dependency
_PACKAGE_BAZ = Package("baz", "0.4.0")
_PACKAGE_BAZ.add_dependency(Factory.create_dependency("quix", "*"))
_PACKAGE_QUIX = Package("quix", "0.5.0")
_PACKAGE_QUIX.add_dependency(Factory.create_dependency("baz", "*"))

# multiple versions of the same package with different transitive dependencies (#9634)
_PACKAGE_SPHINX_7 = Package("sphinx", "7.4.7")
_PACKAGE_SPHINX_7.add_dependency(
    Factory.create_dependency("importlib-metadata", ">=6.0")
)
_PACKAGE_SPHINX_8 = Package("sphinx", "8.0.0")
_PACKAGE_IMPORTLIB_METADATA = Package("importlib-metadata", "8.0.0")

_PACKAGE_MULTI_A1 = Package("a", "1.0.0")
_PACKAGE_MULTI_A1.add_dependency(Factory.create_dependency("b", "*"))
_PACKAGE_MULTI_A2 = Package("a", "2.0.0")
_PACKAGE_MULTI_A2.add_dependency(Factory.create_dependency("c", "*"))
_PACKAGE_MULTI_B1 = Package("b", "1.0.0")
_PACKAGE_MULTI_B1.add_dependency(Factory.create_dependency("d", "*"))
_PACKAGE_MULTI_B2 = Package("b", "2.0.0")
_PACKAGE_MULTI_C = Package("c", "1.0.0")
_PACKAGE_MULTI_D = Package("d", "1.0.0")
_PACKAGE_MULTI_D.add_dependency(Factory.create_dependency("a", "*"))

_PACKAGE_VARIANT_1 = Package(
    "variant", "1.0.0", source_type="url", source_url="https://example.org/a.whl"
)
_PACKAGE_VARIANT_1.add_dependency(Factory.create_dependency("foo", "*"))
_PACKAGE_VARIANT_2 = Package(
    "variant", "1.0.0", source_type="url", source_url="https://example.org/b.whl"
)
_PACKAGE_VARIANT_2.add_dependency(Factory.create_dependency("spam", "*"))


@pytest.mark.parametrize(
    ["packages", "extras", "extra_names", "expected_extra_package_names"],
    [
        # Empty edge case
        ([], {}, [], set()),
        # Selecting no extras is fine
        ([_PACKAGE_FOO], {}, [], set()),
        # An empty extras group should return an empty list
        ([_PACKAGE_FOO], {"group0": []}, ["group0"], set()),
        # Selecting an extras group should return the contained packages
        (
            [_PACKAGE_FOO, _PACKAGE_SPAM, _PACKAGE_BAR],
            {"group0": ["foo"]},
            ["group0"],
            {"foo"},
        ),
        # If a package has dependencies, we should also get their names
        (
            [_PACKAGE_FOO, _PACKAGE_SPAM, _PACKAGE_BAR],
            {"group0": ["bar"], "group1": ["spam"]},
            ["group0"],
            {"bar", "foo"},
        ),
        # Selecting multiple extras should get us the union of all package names
        (
            [_PACKAGE_FOO, _PACKAGE_SPAM, _PACKAGE_BAR],
            {"group0": ["bar"], "group1": ["spam"]},
            ["group0", "group1"],
            {"bar", "foo", "spam"},
        ),
        (
            [_PACKAGE_BAZ, _PACKAGE_QUIX],
            {"group0": ["baz"], "group1": ["quix"]},
            ["group0", "group1"],
            {"baz", "quix"},
        ),
        # Multiple versions of the same package must all be traversed (#9634)
        (
            [_PACKAGE_SPHINX_7, _PACKAGE_SPHINX_8, _PACKAGE_IMPORTLIB_METADATA],
            {"sphinx": ["sphinx"]},
            ["sphinx"],
            {"sphinx", "importlib-metadata"},
        ),
        (
            [_PACKAGE_SPHINX_8, _PACKAGE_SPHINX_7, _PACKAGE_IMPORTLIB_METADATA],
            {"sphinx": ["sphinx"]},
            ["sphinx"],
            {"sphinx", "importlib-metadata"},
        ),
        # Multi-version traversal across multiple levels with cycles
        (
            [
                _PACKAGE_MULTI_A1,
                _PACKAGE_MULTI_A2,
                _PACKAGE_MULTI_B1,
                _PACKAGE_MULTI_B2,
                _PACKAGE_MULTI_C,
                _PACKAGE_MULTI_D,
            ],
            {"ex": ["a"]},
            ["ex"],
            {"a", "b", "c", "d"},
        ),
        # Multiple entries sharing the same name and version from different sources
        (
            [_PACKAGE_VARIANT_1, _PACKAGE_VARIANT_2, _PACKAGE_FOO, _PACKAGE_SPAM],
            {"ex": ["variant"]},
            ["ex"],
            {"variant", "foo", "spam"},
        ),
    ],
)
def test_get_extra_package_names(
    packages: list[Package],
    extras: dict[NormalizedName, list[NormalizedName]],
    extra_names: list[NormalizedName],
    expected_extra_package_names: set[str],
) -> None:
    assert (
        get_extra_package_names(packages, extras, extra_names)
        == expected_extra_package_names
    )
