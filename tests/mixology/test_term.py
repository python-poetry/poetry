from __future__ import annotations

from poetry.core.constraints.version import parse_constraint
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.vcs_dependency import VCSDependency
from poetry.core.version.markers import parse_marker

from poetry.mixology.term import Term


def test_exclusion_does_not_change_the_source_or_marker_of_a_requirement() -> None:
    requirement = Dependency("a", ">=1")
    requirement.transitive_marker = parse_marker("python_version < '3.11'")
    excluded = VCSDependency("a", "git", "https://example.org/a.git")
    excluded.constraint = "2"
    excluded.transitive_marker = parse_marker("python_version >= '3.11'")

    positive = Term(requirement, True)
    negative = Term(excluded, False)
    for result in (positive.intersect(negative), negative.intersect(positive)):
        assert result is not None
        assert result.is_positive()
        assert result.constraint == parse_constraint(">=1,!=2")
        assert not result.dependency.is_direct_origin()
        assert result.dependency.transitive_marker == requirement.transitive_marker
