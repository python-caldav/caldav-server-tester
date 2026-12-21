"""Unit tests for CheckRelatedTo's grading of a save/load round-trip.

The probe saves an event with two RELATED-TO lines (PARENT first, SIBLING
second) and reads it back.  A server that keeps only one of them is
"broken", and the behaviour note has to say which one survived: Bedework 5
keeps the *last* one (its event model holds a single RELATED-TO, and every
line parsed overwrites the previous), not the first.
"""

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet

from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import CheckRelatedTo

PARENT = "RELATED-TO;RELTYPE=PARENT:some-parent-uid"
SIBLING = "RELATED-TO;RELTYPE=SIBLING:some-sibling-uid"


def _make_check(stored_lines: list[str]) -> CheckRelatedTo:
    """A check whose calendar hands back an event carrying ``stored_lines``."""
    obj = Mock()
    obj.data = "\n".join(["BEGIN:VCALENDAR", "BEGIN:VEVENT", *stored_lines, "END:VEVENT", "END:VCALENDAR"])
    cal = Mock()
    cal.save_object.return_value = obj
    client = Mock()
    client.features = FeatureSet()
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker.calendar = cal
    checker.fixture_base_year = 2000
    return CheckRelatedTo(checker)


def _node(check: CheckRelatedTo) -> dict:
    return check.checker.features_checked.is_supported("save-load.icalendar.related-to", dict)


def test_both_lines_kept_is_full() -> None:
    check = _make_check([PARENT, SIBLING])
    check._run_check()
    assert _node(check)["support"] == "full"


def test_no_line_kept_is_unsupported() -> None:
    check = _make_check([])
    check._run_check()
    assert _node(check)["support"] == "unsupported"


@pytest.mark.parametrize(
    "kept,which",
    [(PARENT, "first"), (SIBLING, "last")],
)
def test_one_line_kept_says_which(kept: str, which: str) -> None:
    check = _make_check([kept])
    check._run_check()
    node = _node(check)
    assert node["support"] == "broken"
    assert node["behaviour"].startswith(f"only the {which} RELATED-TO line is kept")


def test_one_mangled_line_kept_names_neither() -> None:
    """A survivor carrying neither value sent is not called first or last."""
    check = _make_check(["RELATED-TO:something-else"])
    check._run_check()
    node = _node(check)
    assert node["support"] == "broken"
    assert "first" not in node["behaviour"]
    assert "last" not in node["behaviour"]
