from __future__ import annotations

from poetry.core.constraints.version import Version
from poetry.core.constraints.version import parse_constraint
from poetry.core.packages.dependency import Dependency
from poetry.core.version.markers import parse_marker

from poetry.mixology.set_relation import SetRelation
from poetry.mixology.term import LabeledTerm
from poetry.mixology.term import Term


def test_marker_does_not_change_disjointness() -> None:
    left = Dependency("a", "2")
    left.transitive_marker = parse_marker("sys_platform == 'linux'")
    right = Dependency("a", ">=1")
    right.transitive_marker = parse_marker("sys_platform == 'win32'")
    positive = LabeledTerm.from_dependency(left, True).term
    negative = LabeledTerm.from_dependency(right, False).term

    assert positive.relation(negative) == SetRelation.DISJOINT
    assert negative.relation(positive) == SetRelation.DISJOINT
    assert positive.intersect(negative) is None


def test_term_set_relations() -> None:
    terms = [
        Term("a", parse_constraint(constraint), positive)
        for constraint in ("*", "1", "<2", ">=2", ">=1,<3", "!=2")
        for positive in (False, True)
    ]
    for left in terms:
        for right in terms:
            intersection = left.intersect(right)
            assert intersection == right.intersect(left)
            assert (intersection is None) == (
                left.relation(right) == SetRelation.DISJOINT
            )
            assert (left.difference(right) is None) == (
                left.relation(right) == SetRelation.SUBSET
            )


def test_excluding_a_local_build_rules_out_that_build() -> None:
    any_version = Term("a", parse_constraint("*"), True)
    cpu = Term("a", parse_constraint("1+cpu"), True)
    remaining = any_version.difference(cpu)
    assert remaining is not None
    assert remaining.relation(cpu) == SetRelation.DISJOINT
    assert remaining.constraint.allows(Version.parse("1"))
