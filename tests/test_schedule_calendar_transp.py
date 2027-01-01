"""Whether schedule-calendar-transp (RFC 6638 section 9.1) can be set to both
values, is kept and is respected by a free-busy-query, and whether a new
calendar counts as opaque."""

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import DAVError, PropsetError

from caldav_server_tester.checks import CheckScheduleCalendarTransp, CheckScheduleCalendarTranspScheduling

FEATURE = CheckScheduleCalendarTransp.FEATURE
OBSERVATION = CheckScheduleCalendarTransp.OBSERVATION
TRANSP = "{urn:ietf:params:xml:ns:caldav}schedule-calendar-transp"
C = "{urn:ietf:params:xml:ns:caldav}"


class TranspCalendar:
    """``default`` is the value a new calendar has (None: no property),
    ``refuse`` the values a PROPPATCH is refused for, ``keep`` whether a value
    set is read back, ``respect`` whether it changes the busy time."""

    def __init__(
        self,
        default=None,
        refuse=(),
        keep=True,
        respect=True,
        refuse_events=False,
        broken=False,
        unreadable=False,
        stores=None,
        foreign_busy=False,
    ):
        ## foreign_busy: another calendar of the user is busy all the time
        ## stores: what a PROPPATCH stores instead of the value asked for
        self.stores = stores or {}
        self.foreign_busy = foreign_busy
        self.unreadable = unreadable
        self.stored = default
        self.effective = default or "opaque"
        self.refuse, self.keep, self.respect = refuse, keep, respect
        self.refuse_events, self.broken = refuse_events, broken
        self.events = []
        self.set = []
        self.deleted = False

    def set_properties(self, properties):
        [prop] = properties
        assert prop.tag == TRANSP
        [child] = prop.children
        value = child.tag.removeprefix(C)
        assert value in ("opaque", "transparent")
        self.set.append(value)
        if value in self.refuse:
            raise DAVError("403 Forbidden")
        value = self.stores.get(value, value)
        if self.keep:
            self.stored = value
        if self.respect:
            self.effective = value

    def get_properties(self, properties, parse_props=True):
        assert [prop.tag for prop in properties] == [TRANSP]
        assert parse_props is False
        if self.unreadable:
            raise DAVError("403 Forbidden")
        if self.stored is None:
            return {}
        return {TRANSP: [Mock(tag=C + self.stored)]}

    def add_event(self, ical):
        if self.refuse_events:
            raise DAVError("403 Forbidden")
        assert "TRANSP:OPAQUE" in ical
        self.events.append(ical)

    def _query(self, body, depth, method):
        if self.broken:
            raise DAVError("500 Internal Server Error")
        attributes = body.children[0].attributes
        return Mock(raw=self.answer(attributes["start"], attributes["end"]))

    def answer(self, start, end):
        ## the event lasts from 10:00 to 11:00 UTC on 2027-01-15
        overlaps = start < "20270115T110000Z" and end > "20270115T100000Z"
        busy = self.foreign_busy or self.events and self.effective == "opaque" and overlaps
        lines = ["FREEBUSY:20270115T100000Z/20270115T110000Z"] if busy else []
        answer = ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VFREEBUSY", *lines, "END:VFREEBUSY", "END:VCALENDAR", ""]
        return "\r\n".join(answer)

    def delete(self):
        self.deleted = True


FEATURES = {"freebusy-query": {"support": "full"}, "create-calendar": {"support": "full"}}


def _run(cal, features=None, second_calendar=None):
    checker = Mock()
    checker._features_checked = FeatureSet(features or FEATURES)
    checker.features_checked = checker._features_checked
    checker.debug_mode = None
    checker.fixture_base_year = 2027
    check = CheckScheduleCalendarTransp(checker)
    check.second_calendar = second_calendar or Mock(return_value=cal)
    check._run_check()
    ## what the check set itself, not what a parent passes down
    found = checker._features_checked.dotted_feature_set_list(compact=False)
    verdict, observed = found.get(FEATURE), found.get(OBSERVATION)
    return verdict, observed, check


@pytest.mark.parametrize(("default", "opaque"), [(None, True), ("opaque", True), ("transparent", False)])
def test_default_is_observed(default, opaque):
    cal = TranspCalendar(default=default)
    _, observed, _ = _run(cal)
    assert observed == {"value": opaque}
    assert cal.deleted


@pytest.mark.parametrize("default", [None, "opaque", "transparent"])
def test_set_kept_and_respected_is_full(default):
    cal = TranspCalendar(default=default)
    verdict, _, _ = _run(cal)
    assert verdict["support"] == "full"
    assert sorted(cal.set) == ["opaque", "transparent"]


def test_both_values_are_set_explicitly_and_the_calendar_ends_opaque():
    cal = TranspCalendar()
    _run(cal)
    assert cal.set == ["transparent", "opaque"]


@pytest.mark.parametrize("refused", [("transparent",), ("opaque",), ("opaque", "transparent")])
def test_refused_is_ungraceful(refused):
    verdict, _, _ = _run(TranspCalendar(refuse=refused))
    assert verdict["support"] == "ungraceful"
    for value in refused:
        assert value in verdict["behaviour"]


def test_not_kept_is_unsupported():
    verdict, _, _ = _run(TranspCalendar(keep=False, respect=False))
    assert verdict["support"] == "unsupported"
    assert "not kept" in verdict["behaviour"]


def test_ignored_is_unsupported():
    """Stalwart: transparent leaves the calendar opaque, as it was"""
    verdict, _, _ = _run(TranspCalendar(stores={"transparent": "opaque"}))
    assert verdict == {"support": "unsupported", "behaviour": "transparent is not kept"}


def test_set_to_the_other_value_is_broken_also_in_a_report():
    """Bedework 3: a new calendar is transparent, and a PROPPATCH setting
    transparent, answered with success, makes it opaque"""
    cal = TranspCalendar(default="transparent", stores={"transparent": "opaque"})
    verdict, observed, _ = _run(cal)
    assert observed == {"value": False}
    assert verdict == {"support": "broken", "behaviour": "setting transparent makes the calendar opaque"}


def test_kept_but_not_respected_is_unsupported():
    """Baikal, Nextcloud, Davis, Cyrus, CCS: the property is for the busy
    time of RFC 6638, which the free-busy-query REPORT of RFC 4791 need not
    follow"""
    verdict, _, _ = _run(TranspCalendar(respect=False))
    assert verdict["support"] == "unsupported"
    assert "transparent" in verdict["behaviour"]


@pytest.mark.parametrize("refused", ["transparent", "opaque"])
def test_the_worst_problem_decides(refused):
    """one value refused, the other not kept"""
    verdict, _, _ = _run(TranspCalendar(refuse=(refused,), keep=False))
    assert verdict["support"] == "unsupported"
    kept = {"transparent": "opaque", "opaque": "transparent"}[refused]
    assert f"setting {refused} is refused" in verdict["behaviour"]
    assert f"{kept} is not kept" in verdict["behaviour"]


def test_a_property_that_cannot_be_read_is_not_observed():
    verdict, observed, _ = _run(TranspCalendar(unreadable=True))
    assert observed is None
    assert verdict == {
        "support": "unsupported",
        "behaviour": "transparent cannot be read back; opaque cannot be read back",
    }


def test_respected_but_not_read_back_is_unsupported():
    """The property must be readable too"""
    verdict, _, _ = _run(TranspCalendar(keep=False))
    assert verdict["support"] == "unsupported"


def test_transparent_calendar_where_opaque_is_ignored_is_unsupported():
    """opaque kept, but the events stay invisible"""
    cal = TranspCalendar(default="transparent")
    cal.respect = False
    verdict, _, _ = _run(cal)
    assert verdict["support"] == "unsupported"
    assert "opaque" in verdict["behaviour"]


def test_without_free_busy_query_only_the_default_is_observed():
    cal = TranspCalendar(default="transparent")
    verdict, observed, _ = _run(cal, {**FEATURES, "freebusy-query": {"support": "unsupported"}})
    assert verdict is None
    assert observed == {"value": False}
    assert not cal.set and not cal.events


@pytest.mark.parametrize("calendar", ["not made", "refused"])
def test_without_free_busy_query_and_calendar_nothing_is_recorded(calendar):
    features = {**FEATURES, "freebusy-query": {"support": "unsupported"}}
    if calendar == "not made":
        features["create-calendar"] = {"support": "unsupported"}
    refused = Mock(side_effect=DAVError("403 Forbidden"))
    verdict, observed, _ = _run(TranspCalendar(), features, second_calendar=refused if calendar == "refused" else None)
    assert verdict is None
    assert observed is None


def test_where_no_calendar_can_be_created_nothing_is_observed():
    verdict, observed, check = _run(TranspCalendar(), {**FEATURES, "create-calendar": {"support": "unsupported"}})
    assert not check.second_calendar.called
    assert verdict["support"] == "unknown"
    assert observed is None


def test_a_calendar_that_cannot_be_created_is_unknown():
    verdict, observed, _ = _run(None, second_calendar=Mock(side_effect=DAVError("403 Forbidden")))
    assert verdict["support"] == "unknown"
    assert observed is None


def test_a_reused_calendar_says_nothing_about_the_default():
    """Where calendars cannot be deleted, second_calendar() hands back the
    one an earlier run left, with whatever that run set"""
    cal = TranspCalendar(default="opaque")
    verdict, observed, _ = _run(cal, {**FEATURES, "delete-calendar": {"support": "unsupported"}})
    assert observed is None
    assert verdict["support"] == "full"


def test_an_event_that_is_refused_is_unknown():
    cal = TranspCalendar(refuse_events=True)
    verdict, observed, _ = _run(cal)
    assert verdict["support"] == "unknown"
    assert observed == {"value": True}
    assert cal.deleted


def test_a_failing_free_busy_query_is_unknown():
    cal = TranspCalendar(broken=True)
    verdict, _, _ = _run(cal)
    assert verdict["support"] == "unknown"
    assert cal.deleted


def test_a_calendar_that_cannot_be_deleted_does_not_stop_it():
    cal = TranspCalendar()
    cal.delete = Mock(side_effect=DAVError("403 Forbidden"))
    verdict, _, _ = _run(cal)
    assert verdict["support"] == "full"
    cal.delete.assert_called_once()


def test_the_definitions_are_known():
    assert FeatureSet.FEATURES[OBSERVATION]["type"] == "server-observation"
    assert FeatureSet.FEATURES[OBSERVATION]["default"] == {"value": True}
    assert FeatureSet.FEATURES[FEATURE]["default"] == {"support": "full"}


def test_the_status_of_a_refusal_is_the_one_of_the_propstat():
    """Xandikos answers the PROPPATCH with a 207 holding a 403"""
    cal = TranspCalendar(refuse=("transparent",))
    cal.set_properties = Mock(
        side_effect=PropsetError(
            '207 Multi-Status\n\n<multistatus xmlns="DAV:"><response><propstat>'
            "<status>HTTP/1.1 403 Forbidden</status></propstat></response></multistatus>"
        )
    )
    verdict, _, _ = _run(cal)
    assert verdict == {
        "support": "ungraceful",
        "behaviour": "setting transparent is refused with 403; setting opaque is refused with 403",
    }


## --- the same through the schedule outbox (RFC 6638 section 5 and 9.1) ---

SCHEDULING = CheckScheduleCalendarTranspScheduling.FEATURE
ATTENDEE = "mailto:user2@example.com"
OWN, OTHER = "scheduling.freebusy-query", "scheduling.freebusy-query.other"
SCHEDULING_FEATURES = {
    OWN: {"support": "full"},
    OTHER: {"support": "full"},
    "create-calendar": {"support": "full"},
}


def _run_scheduling(
    cal, features=None, attendees=1, address=ATTENDEE, answer=None, second_calendar=None, base_year=2027
):
    """``cal`` is the calendar made in the second user's account; the outbox
    answers for the busy time of that user from it, unless ``answer`` (a
    side effect for freebusy_request()) says otherwise."""
    checker = Mock()
    checker._features_checked = FeatureSet(features or SCHEDULING_FEATURES)
    checker.features_checked = checker._features_checked
    checker.debug_mode = None
    if base_year:
        checker.fixture_base_year = base_year
    else:
        ## only PrepareCalendar sets it
        del checker.fixture_base_year
    attendee = Mock()
    attendee.get_vcal_address.return_value = address
    checker.extra_principals = [attendee][:attendees]

    def freebusy_request(start, end, attendees):
        assert attendees == [address]
        ## keyed by the recipient as the server writes it, with the errors apart
        data = cal.answer(f"{start:%Y%m%dT%H%M%SZ}", f"{end:%Y%m%dT%H%M%SZ}")
        return {address.upper(): Mock(data=data), "errors": {}}

    checker.principal.freebusy_request.side_effect = answer or freebusy_request
    check = CheckScheduleCalendarTranspScheduling(checker)
    check.second_calendar = second_calendar or Mock(return_value=cal)
    check._run_check()
    found = checker._features_checked.dotted_feature_set_list(compact=False)
    return found.get(SCHEDULING), found, check, attendee


def test_scheduling_respected_is_full():
    cal = TranspCalendar()
    verdict, found, check, attendee = _run_scheduling(cal)
    assert verdict == {"support": "full"}
    assert check.second_calendar.call_args.kwargs == {"principal": attendee}
    assert cal.set == ["transparent", "opaque"]
    assert cal.deleted


def test_scheduling_without_a_base_year_uses_its_own(monkeypatch):
    """Run on its own, without PrepareCalendar"""
    monkeypatch.setattr("caldav_server_tester.checks._base_year", lambda: 2027)  # TranspCalendar's year
    verdict, _, _, _ = _run_scheduling(TranspCalendar(), base_year=None)
    assert verdict is not None
    assert verdict["support"] != "unknown"


def test_scheduling_records_no_observation():
    _, found, _, _ = _run_scheduling(TranspCalendar(default="transparent"))
    assert OBSERVATION not in found


def test_scheduling_kept_but_ignored_is_broken():
    verdict, _, _, _ = _run_scheduling(TranspCalendar(respect=False))
    assert verdict == {"support": "broken", "behaviour": "transparent is kept, but the event is busy"}


def test_scheduling_never_busy_is_unknown():
    """CCS counts only the calendars of the free-busy set of the inbox"""
    cal = TranspCalendar(default="transparent", respect=False)
    verdict, _, _, _ = _run_scheduling(cal)
    assert verdict["support"] == "unknown"
    assert "never busy" in verdict["behaviour"]


@pytest.mark.parametrize(
    ("cal", "expected"),
    [
        (
            TranspCalendar(default="transparent", stores={"transparent": "opaque"}, respect=False),
            {"support": "broken", "behaviour": "setting transparent makes the calendar opaque"},
        ),
        (
            TranspCalendar(default="transparent", refuse=("transparent",), respect=False),
            {"support": "ungraceful", "behaviour": "setting transparent is refused with 403"},
        ),
        (
            TranspCalendar(default="transparent", keep=False, respect=False),
            ## a new calendar is transparent already
            {"support": "unsupported", "behaviour": "opaque is not kept"},
        ),
    ],
)
def test_scheduling_never_busy_keeps_what_holds_anyway(cal, expected):
    """The PROPPATCH and the read back say as much where nothing is busy"""
    verdict, _, _, _ = _run_scheduling(cal)
    assert verdict["support"] == expected["support"]
    assert verdict["behaviour"] == expected["behaviour"]


def test_scheduling_window_busy_before_the_event_is_unknown():
    """Another calendar of the second user has busy time then"""
    cal = TranspCalendar(foreign_busy=True)
    verdict, _, _, _ = _run_scheduling(cal)
    assert verdict["support"] == "unknown"
    assert "already busy" in verdict["behaviour"]
    assert not cal.events and not cal.set
    assert cal.deleted


def test_scheduling_never_busy_in_a_report_is_still_graded():
    """A free-busy-query REPORT always counts the calendar it is sent to"""
    verdict, _, _ = _run(TranspCalendar(default="transparent", respect=False))
    assert verdict["support"] == "unsupported"


def test_scheduling_without_a_second_user_is_unknown():
    cal = TranspCalendar()
    verdict, _, check, _ = _run_scheduling(cal, attendees=0)
    assert verdict["support"] == "unknown"
    assert not check.second_calendar.called


def test_scheduling_without_an_address_is_unknown():
    verdict, _, check, _ = _run_scheduling(TranspCalendar(), address=None)
    assert verdict["support"] == "unknown"
    assert not check.second_calendar.called


def test_scheduling_without_an_outbox_query_is_left_unset():
    cal = TranspCalendar()
    features = {**SCHEDULING_FEATURES, OWN: {"support": "unsupported"}, OTHER: {"support": "unknown"}}
    verdict, _, check, _ = _run_scheduling(cal, features)
    assert verdict is None
    assert not check.second_calendar.called


@pytest.mark.parametrize("support", ["ungraceful", "broken", "unknown"])
def test_scheduling_without_the_second_users_busy_time_is_unknown(support):
    """The probe asks for the busy time of the second user.  Left unset, the
    feature would take the verdict of the own busy time, which is full"""
    features = {**SCHEDULING_FEATURES, OTHER: {"support": support}}
    verdict, _, check, _ = _run_scheduling(TranspCalendar(), features)
    assert verdict["support"] == "unknown"
    assert "busy time of the second user" in verdict["behaviour"]
    assert not check.second_calendar.called


def test_scheduling_needs_only_the_second_users_busy_time():
    features = {**SCHEDULING_FEATURES, OWN: {"support": "ungraceful"}}
    verdict, _, _, _ = _run_scheduling(TranspCalendar(), features)
    assert verdict == {"support": "full"}


def test_scheduling_calendar_that_cannot_be_made_is_unknown():
    refused = Mock(side_effect=DAVError("403 Forbidden"))
    verdict, _, _, _ = _run_scheduling(TranspCalendar(), second_calendar=refused)
    assert verdict["support"] == "unknown"


def test_scheduling_answer_with_an_error_only_is_unknown():
    errors = Mock(return_value={"errors": {ATTENDEE: "3.7;Invalid calendar user"}})
    verdict, _, _, _ = _run_scheduling(TranspCalendar(), answer=errors)
    assert verdict["support"] == "unknown"
    assert "3.7" in verdict["behaviour"]


def test_scheduling_answer_caldav_cannot_parse_is_unknown():
    """caldav asserts that the answer is a schedule-response"""
    verdict, _, _, _ = _run_scheduling(TranspCalendar(), answer=AssertionError)
    assert verdict["support"] == "unknown"
