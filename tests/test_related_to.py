"""save-load.icalendar.related-to is probed by PrepareCalendar.

The probe used to live in a check class of its own, CheckRelatedTo, while
the other basic save-load features are measured where the fixtures are
written.  It now runs in PrepareCalendar; the feature it reports and its
verdicts are unchanged: an event with two RELATED-TO lines is saved and
loaded back, and the number of RELATED-TO lines that survive is graded.
"""

from typing import Any
from unittest.mock import Mock

import pytest
from caldav import Event
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import AuthorizationError, PutError

from caldav_server_tester import checks
from caldav_server_tester.caldav_server_tester import _feature_to_check_name
from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import (
    CheckGetCurrentUserPrincipal,
    CheckMakeDeleteCalendar,
    PrepareCalendar,
)

FEATURE = "save-load.icalendar.related-to"


def _fixture_object(uid: str) -> Mock:
    """A saved calendar object, good enough for the fixture bookkeeping."""
    obj = Mock()
    obj.component = {"uid": uid}
    obj.icalendar_component = {"UID": uid}
    obj.icalendar_instance.subcomponents = []
    obj.data = f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:{uid}\nEND:VEVENT\nEND:VCALENDAR\n"
    return obj


def _probe_object(related_to_kept: int) -> Mock:
    """The RELATED-TO probe event as loaded back, with ``related_to_kept`` of
    its two RELATED-TO lines left in it."""
    lines = ["RELATED-TO;RELTYPE=PARENT:some-parent-uid", "RELATED-TO;RELTYPE=SIBLING:some-sibling-uid"]
    obj = _fixture_object("csc_related_to_x")
    obj.data = "\n".join(["BEGIN:VCALENDAR", "BEGIN:VEVENT", *lines[:related_to_kept], "END:VEVENT", "END:VCALENDAR"])
    return obj


def _checker(probe_outcome: Any) -> tuple[ServerQuirkChecker, list[str], list[Mock]]:
    """A checker whose server stores the fixtures and answers the RELATED-TO
    probe with ``probe_outcome``: the object to load back, or an exception to
    raise on the PUT.  Returns the checker, the iCalendar data PUT, and the
    probe objects handed out."""
    puts: list[str] = []
    probes: list[Mock] = []

    def save_object(*largs: Any, **kwargs: Any) -> Mock:
        if len(largs) > 1 and "RELATED-TO" in largs[1]:
            assert largs[0] is Event
            puts.append(largs[1])
            if isinstance(probe_outcome, Exception):
                raise probe_outcome
            probes.append(probe_outcome)
            return probe_outcome
        return _fixture_object(kwargs.get("uid", "csc_from_ical"))

    calendar = Mock()
    calendar.save_object = save_object
    calendar.todos.return_value = []
    calendar.journals.return_value = []
    calendar.search.return_value = []
    calls = {"n": 0}

    def events() -> list[Mock]:
        calls["n"] += 1
        return [] if calls["n"] <= 2 else [_fixture_object("csc_simple_event1")]

    calendar.events = events

    client = Mock()
    ## No "@" in the username: the url.encode-at principal axis does not arise
    client.username = None
    client.features = FeatureSet()
    client.features.copy_feature_set({"test-calendar.compatibility-tests": {}}, collapse=False)
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker.principal = Mock()
    checker.expected_features = client.features
    checker._checks_run.add(CheckGetCurrentUserPrincipal)
    checker._checks_run.add(CheckMakeDeleteCalendar)
    checker._features_checked.copy_feature_set({"create-calendar": {"support": "full"}}, collapse=False)
    checker.principal.calendar.return_value = calendar
    checker.principal.make_calendar.return_value = calendar
    return checker, puts, probes


def _verdict(checker: ServerQuirkChecker) -> dict:
    return checker.features_checked.is_supported(FEATURE, return_type=dict)


def test_no_check_class_of_its_own():
    assert not hasattr(checks, "CheckRelatedTo")
    assert FEATURE in PrepareCalendar.features_to_be_checked
    assert _feature_to_check_name(FEATURE) == "PrepareCalendar"


@pytest.mark.parametrize(
    "kept, support",
    [(2, "full"), (1, "broken"), (0, "unsupported")],
    ids=["both-kept", "first-kept", "none-kept"],
)
def test_verdict_from_the_related_to_lines_kept(kept, support):
    checker, puts, probes = _checker(_probe_object(kept))
    PrepareCalendar(checker).run_check()
    assert _verdict(checker)["support"] == support
    if support == "broken":
        assert _verdict(checker)["behaviour"] == (
            "first RELATED-TO line preserved but subsequent RELATED-TO lines are stripped"
        )
    ## One probe event, two RELATED-TO lines, a throw-away csc_ UID, deleted again
    [ical] = puts
    assert ical.count("RELATED-TO") == 2
    assert "UID:csc_related_to_" in ical
    [probe] = probes
    probe.load.assert_called_once()
    probe.delete.assert_called_once()


def test_refusal_is_ungraceful():
    checker, _puts, _probes = _checker(AuthorizationError(url="http://localhost/cal/x.ics", reason="Forbidden"))
    PrepareCalendar(checker).run_check()
    assert _verdict(checker)["support"] == "ungraceful"
    ## The rest of PrepareCalendar is unaffected
    assert checker.features_checked.is_supported("save-load.event")


def test_no_answer_is_unknown():
    """A PUT that got no answer says nothing about RELATED-TO."""
    checker, _puts, _probes = _checker(PutError("503 Service Unavailable"))
    PrepareCalendar(checker).run_check()
    assert _verdict(checker)["support"] == "unknown"
    assert checker.features_checked.is_supported("save-load.event")


def test_probe_runs_after_the_other_post_fixture_probes(monkeypatch):
    """A PUT without an answer ends PrepareCalendar, so the probe goes last:
    a 503 on it must not leave get-by-url, stable-url or encode-at unmeasured."""
    order: list[str] = []
    for name in ("_check_get_by_url", "_check_stable_url", "_check_encode_at"):
        monkeypatch.setattr(PrepareCalendar, name, lambda self, calendar, name=name: order.append(name))
    original = PrepareCalendar._check_related_to

    def related_to(self: PrepareCalendar, calendar: Any) -> None:
        order.append("_check_related_to")
        original(self, calendar)

    monkeypatch.setattr(PrepareCalendar, "_check_related_to", related_to)
    checker, _puts, _probes = _checker(PutError("503 Service Unavailable"))
    PrepareCalendar(checker).run_check()
    assert order == ["_check_get_by_url", "_check_stable_url", "_check_encode_at", "_check_related_to"]


def test_old_check_name_still_runs_prepare_calendar(caplog):
    """`--run-checks CheckRelatedTo` keeps working until a major release."""
    checker, puts, _probes = _checker(_probe_object(2))
    with caplog.at_level("WARNING"):
        checker.check_one("CheckRelatedTo")
    assert _verdict(checker)["support"] == "full"
    assert puts
    assert "CheckRelatedTo" in caplog.text and "PrepareCalendar" in caplog.text
