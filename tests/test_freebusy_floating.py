"""Where a free-busy-query places all-day events and floating times, and
whether the events of a new calendar count as busy time.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import icalendar
import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.elements import cdav
from caldav.lib.error import DAVError

from caldav_server_tester.checks import (
    CheckFreeBusyFloating,
    CheckNewCalendarOpaque,
    _with_zone,
    busy_periods,
)

FLOATING = CheckFreeBusyFloating.FEATURE
OPAQUE = CheckNewCalendarOpaque.FEATURE
MARQUESAS = timezone(timedelta(hours=-9, minutes=-30))
UTC = timezone.utc
CALENDAR = ("BEGIN:VCALENDAR\r\n", "END:VCALENDAR\r\n")


def _time(text):
    return datetime.strptime(text, "%Y%m%dT%H%M%S" if "T" in text else "%Y%m%d")


class FakeCalendar:
    """``placed`` is the zone the busy times are put in, ``selected`` the one
    the events are looked for in (the same, unless given)."""

    def __init__(
        self,
        placed=MARQUESAS,
        selected=None,
        refuse=(),
        keep_zone=True,
        transparent=False,
        broken=False,
        error=None,
        answer=None,
        line="FREEBUSY:{0:%Y%m%dT%H%M%SZ}/{1:%Y%m%dT%H%M%SZ}",
    ):
        ## one zone for both events, or one for the all-day and one for the floating event
        self.placed = placed if isinstance(placed, tuple) else (placed, placed)
        selected = selected or self.placed
        self.selected = selected if isinstance(selected, tuple) else (selected, selected)
        self.error = error or DAVError("403 Forbidden")
        self.answer, self.line = answer, line
        self.refuse, self.keep_zone, self.broken = refuse, keep_zone, broken
        self.transparent = transparent
        self.zone = None
        self.events = []
        self.deleted = False

    def set_properties(self, properties):
        for prop in properties:
            if prop.tag == cdav.CalendarTimeZone.tag:
                if "zone" in self.refuse:
                    raise self.error
                self.zone = prop.value if self.keep_zone is True else self.keep_zone
            else:
                if "transp" in self.refuse:
                    raise self.error
                assert prop.tag == "{urn:ietf:params:xml:ns:caldav}schedule-calendar-transp"
                assert [child.tag for child in prop.children] == ["{urn:ietf:params:xml:ns:caldav}opaque"]
                self.transparent = False

    def get_properties(self, properties, parse_props=True):
        if self.zone is None:
            return {}
        return {cdav.CalendarTimeZone.tag: self.zone}

    def add_event(self, ical):
        if "events" in self.refuse:
            raise self.error
        self.events.append(dict(line.split(":", 1) for line in ical.split("\r\n") if ":" in line))

    def _interval(self, event, zones):
        zone = zones["VALUE=DATE" not in "".join(event)]
        times = [value for name, value in event.items() if name.startswith(("DTSTART", "DTEND"))]
        return tuple(_time(time).replace(tzinfo=zone).astimezone(UTC) for time in times)

    def _query(self, body, depth, method):
        if self.broken:
            raise self.error
        if self.answer is not None:
            return Mock(raw=self.answer)
        start, end = (
            datetime.strptime(body.children[0].attributes[name], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            for name in ("start", "end")
        )
        lines = []
        for event in self.events:
            begin, finish = self._interval(event, self.selected)
            busy = not self.transparent and event["TRANSP"] == "OPAQUE"
            if busy and begin < end and finish > start:
                lines.append(self.line.format(*self._interval(event, self.placed)))
        answer = ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VFREEBUSY", *lines, "END:VFREEBUSY", "END:VCALENDAR", ""]
        return Mock(raw="\r\n".join(answer))

    def delete(self):
        self.deleted = True


def _checker(features):
    checker = Mock()
    checker._features_checked = FeatureSet(features)
    checker.features_checked = checker._features_checked
    checker.debug_mode = None
    checker.fixture_base_year = 2027
    return checker


def _run(check_class, cal, features=None):
    checker = _checker(features or {"freebusy-query": {"support": "full"}})
    check = check_class(checker)
    check.second_calendar = Mock(return_value=cal)
    check._run_check()
    return checker._features_checked.is_supported(check.FEATURE, return_type=dict), check


def test_placed_in_the_calendar_time_zone_is_full():
    cal = FakeCalendar()
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == "full"
    assert cal.deleted
    assert len(cal.events) == 2


def test_selected_as_if_in_utc_is_quirk():
    """sabre/dav"""
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(placed=MARQUESAS, selected=UTC))
    assert verdict["support"] == "quirk"
    assert "an all-day event is left out" in verdict["behaviour"]
    assert "an event at a floating time is left out" in verdict["behaviour"]


@pytest.mark.parametrize("hours", [hours / 2 for hours in range(-24, 29) if hours != -19])
def test_selected_in_another_time_zone_is_quirk(hours):
    cal = FakeCalendar(placed=MARQUESAS, selected=timezone(timedelta(hours=hours)))
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == "quirk"
    assert "an all-day event is left out" in verdict["behaviour"]
    assert "an event at a floating time is left out" in verdict["behaviour"]


def test_placed_in_utc_is_unsupported():
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(placed=UTC))
    assert verdict["support"] == "unsupported"
    assert verdict["behaviour"] == "an all-day event is placed in UTC; an event at a floating time is placed in UTC"


@pytest.mark.parametrize("hours", [14, 1, -5, -8, -12])
def test_server_that_uses_its_own_time_zone_is_unsupported(hours):
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(placed=timezone(timedelta(hours=hours))))
    assert verdict["support"] == "unsupported"
    assert verdict["behaviour"] == (
        "an all-day event is placed in another time zone; an event at a floating time is placed in another time zone"
    )


def test_time_zone_set_is_the_one_asked_for():
    cal = FakeCalendar()
    _run(CheckFreeBusyFloating, cal)
    [zone] = icalendar.Calendar.from_ical(cal.zone).walk("VTIMEZONE")
    assert zone["TZID"] == CheckFreeBusyFloating.ZONE
    [standard] = zone.walk("STANDARD")
    in_database = datetime(2027, 1, 20, tzinfo=ZoneInfo(CheckFreeBusyFloating.ZONE)).utcoffset()
    assert standard["TZOFFSETTO"].td == in_database == timedelta(hours=-CheckFreeBusyFloating.OFFSET)


def test_search_delay_is_waited_for(monkeypatch):
    waited = []
    monkeypatch.setattr("caldav.search.CalDAVSearcher._csc_search_delay", 7, raising=False)
    monkeypatch.setattr("caldav_server_tester.checks.time.sleep", waited.append)
    _run(CheckFreeBusyFloating, FakeCalendar())
    assert waited == [7]


@pytest.mark.parametrize("check_class", [CheckFreeBusyFloating, CheckNewCalendarOpaque])
def test_calendar_that_cannot_be_deleted_does_not_stop_it(check_class):
    cal = FakeCalendar()
    cal.delete = Mock(side_effect=DAVError("403 Forbidden"))
    features = {"freebusy-query": {"support": "full"}, "create-calendar": {"support": "full"}}
    verdict, _ = _run(check_class, cal, features)
    assert verdict["support"] == "full"
    cal.delete.assert_called_once()


@pytest.mark.parametrize("check_class", [CheckFreeBusyFloating, CheckNewCalendarOpaque])
@pytest.mark.parametrize("support", ["full", "unsupported"])
def test_calendar_is_created_only_where_that_works(check_class, support):
    features = {"freebusy-query": {"support": "full"}, "create-calendar": {"support": support}}
    verdict, check = _run(check_class, FakeCalendar(), features)
    assert check.second_calendar.called == (support == "full")
    assert verdict["support"] == ("full" if support == "full" else "unknown")


@pytest.mark.parametrize(
    "lines",
    [
        "FREEBUSY:20270120/20270121",
        "FREEBUSY;VALUE=TEXT:busy",
        "FREEBUSY:20270120T100000Z/20270120T110000",
        "FBTYPE:BUSY\r\nDTSTART:20270120T100000Z",
        "FBTYPE:BUSY\r\nDTEND:20270120T100000Z",
    ],
)
def test_malformed_answer_never_stops_it(lines):
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(line=lines))
    assert verdict["support"] == "unknown"


@pytest.mark.parametrize("error", [AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError])
def test_answer_that_cannot_be_used_is_unknown(error, monkeypatch):
    monkeypatch.setattr("caldav_server_tester.checks.busy_periods", Mock(side_effect=error("bad")))
    cal = FakeCalendar()
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == "unknown"
    assert f"cannot be read: {error('bad')!r}" in verdict["behaviour"]
    assert cal.deleted


BERLIN = timezone(timedelta(hours=1))
PACIFIC = timezone(timedelta(hours=-8))


@pytest.mark.parametrize(
    ("cal", "behaviour"),
    [
        (
            FakeCalendar(placed=BERLIN),
            "an all-day event is placed in another time zone; an event at a floating time is placed in another time zone",
        ),
        (
            FakeCalendar(placed=PACIFIC),
            "an all-day event is placed in another time zone; an event at a floating time is placed in another time zone",
        ),
        (FakeCalendar(placed=(UTC, MARQUESAS)), "an all-day event is placed in UTC"),
        (FakeCalendar(placed=(MARQUESAS, UTC)), "an event at a floating time is placed in UTC"),
        (
            FakeCalendar(placed=(MARQUESAS, UTC), selected=(UTC, UTC)),
            "an all-day event is left out of a range overlapping it in the calendar's time zone only; "
            "an event at a floating time is placed in UTC",
        ),
    ],
    ids=["server_zone_east", "server_zone_west", "all_day_in_utc", "floating_in_utc", "quirk_and_utc"],
)
def test_not_placed_in_the_calendar_time_zone_is_unsupported(cal, behaviour):
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict == {"support": "unsupported", "behaviour": behaviour}


@pytest.mark.parametrize("selected", [UTC, BERLIN, PACIFIC])
def test_placed_right_and_looked_for_elsewhere_is_quirk(selected):
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(selected=selected))
    assert verdict["support"] == "quirk"
    assert "an all-day event is left out" in verdict["behaviour"]
    assert "an event at a floating time is left out" in verdict["behaviour"]


@pytest.mark.parametrize(
    ("selected", "what"),
    [((UTC, MARQUESAS), "an all-day event"), ((MARQUESAS, UTC), "an event at a floating time")],
)
def test_one_of_them_looked_for_elsewhere_is_quirk(selected, what):
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(selected=selected))
    assert verdict["support"] == "quirk"
    assert verdict["behaviour"] == f"{what} is left out of a range overlapping it in the calendar's time zone only"


def test_one_of_them_not_reported_is_unsupported():
    cal = FakeCalendar()
    interval = cal._interval
    cal._interval = lambda event, zones: (
        interval(event, zones) if "floating" in event["UID"] else (datetime.max.replace(tzinfo=UTC),) * 2
    )
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict == {
        "support": "unsupported",
        "behaviour": "an all-day event is not reported at a time that can be placed",
    }


def test_nothing_reported_is_unknown():
    cal = FakeCalendar()
    cal._interval = lambda event, zones: (datetime.max.replace(tzinfo=UTC),) * 2
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == "unknown"
    assert "has none of the events" in verdict["behaviour"]


def test_floating_answer_is_unknown():
    cal = FakeCalendar(line="FREEBUSY:{0:%Y%m%dT%H%M%S}/{1:%Y%m%dT%H%M%S}")
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == "unknown"
    assert "has none of the events at a time that can be placed" in verdict["behaviour"]


@pytest.mark.parametrize("selected", [MARQUESAS, UTC])
def test_answer_with_a_tzid_is_read(selected):
    """Against RFC 5545, but icalendar reads it, in version 7 without the time zone"""
    cal = FakeCalendar(selected=selected, line="FREEBUSY;TZID=Pacific/Marquesas:{0:%Y%m%dT%H%M%S}/{1:%Y%m%dT%H%M%S}")
    interval = cal._interval
    cal._interval = lambda event, zones: tuple(
        time.astimezone(MARQUESAS) if zones is cal.placed else time for time in interval(event, zones)
    )
    cal.selected = tuple(cal.selected) if cal.selected is not cal.placed else (MARQUESAS, MARQUESAS)
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == ("full" if selected is MARQUESAS else "quirk")


def test_answer_that_cannot_be_read_is_unknown():
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(answer="<html/>"))
    assert verdict["support"] == "unknown"
    assert "cannot be read" in verdict["behaviour"]


@pytest.mark.parametrize("cal", [{"refuse": ("zone",)}, {"refuse": ("events",)}, {"broken": True}])
def test_no_answer_from_the_server_is_raised(cal):
    error = DAVError("503 Service Unavailable")
    error.status = 503
    with pytest.raises(DAVError):
        _run(CheckFreeBusyFloating, FakeCalendar(error=error, **cal))


def test_event_that_is_refused_is_unknown():
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(refuse=("events",)))
    assert verdict["behaviour"] == "cannot test, an event cannot be stored"


@pytest.mark.parametrize(
    "cal",
    [
        FakeCalendar(refuse=("zone",)),
        FakeCalendar(keep_zone=None),
        FakeCalendar(keep_zone=CheckFreeBusyFloating.VTIMEZONE.replace("Pacific/Marquesas", "Etc/UTC")),
        FakeCalendar(refuse=("events",)),
        FakeCalendar(broken=True),
    ],
)
def test_what_cannot_be_probed_is_unknown(cal):
    verdict, _ = _run(CheckFreeBusyFloating, cal)
    assert verdict["support"] == "unknown"
    assert cal.deleted


@pytest.mark.parametrize("check_class", [CheckFreeBusyFloating, CheckNewCalendarOpaque])
def test_a_calendar_that_cannot_be_created_is_unknown(check_class):
    checker = _checker({"freebusy-query": {"support": "full"}, "create-calendar": {"support": "full"}})
    check = check_class(checker)
    check.second_calendar = Mock(side_effect=DAVError("403 Forbidden"))
    check._run_check()
    assert checker._features_checked.is_supported(check.FEATURE, return_type=dict)["support"] == "unknown"


def test_no_free_busy_query_leaves_the_feature_unset():
    cal = FakeCalendar()
    verdict, _ = _run(CheckFreeBusyFloating, cal, {"freebusy-query": {"support": "unsupported"}})
    assert not cal.events


def test_a_transparent_calendar_is_made_opaque():
    """Bedework creates calendars transparent, so nothing would be busy"""
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(transparent=True))
    assert verdict["support"] == "full"


def test_an_opaque_that_cannot_be_set_does_not_stop_it():
    verdict, _ = _run(CheckFreeBusyFloating, FakeCalendar(refuse=("transp",)))
    assert verdict["support"] == "full"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({}, "full"),
        ({"tag": "{urn:ietf:params:xml:ns:caldav}opaque"}, "full"),
        ({"tag": "{urn:ietf:params:xml:ns:caldav}transparent"}, "unsupported"),
    ],
)
def test_new_calendar_opaque(answer, expected):
    cal = Mock()
    child = Mock(tag=answer.get("tag"))
    cal.get_properties.return_value = (
        {"{urn:ietf:params:xml:ns:caldav}schedule-calendar-transp": [child]} if answer else {}
    )
    verdict, check = _run(CheckNewCalendarOpaque, cal, {"create-calendar": {"support": "full"}})
    assert verdict["support"] == expected
    assert cal.get_properties.call_args.kwargs == {"parse_props": False}
    cal.delete.assert_called_once()


def test_new_calendar_opaque_is_unknown_where_none_can_be_created():
    verdict, _ = _run(CheckNewCalendarOpaque, Mock(), {"create-calendar": {"support": "unsupported"}})
    assert verdict["support"] == "unknown"


def test_busy_periods_reads_duration_and_radicale_components():
    raw = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "BEGIN:VFREEBUSY",
            "FREEBUSY:20270120T100000Z/PT1H",
            "FREEBUSY;FBTYPE=FREE:20270120T120000Z/20270120T130000Z",
            "FREEBUSY:20270120T140000/20270120T150000",
            "END:VFREEBUSY",
            "BEGIN:VFREEBUSY",
            "DTSTART:20270121T100000Z",
            "DTEND:20270121T110000Z",
            "FBTYPE:BUSY",
            "END:VFREEBUSY",
            "END:VCALENDAR",
            "",
        ]
    )
    assert busy_periods(raw) == [
        (datetime(2027, 1, 20, 10, tzinfo=UTC), datetime(2027, 1, 20, 11, tzinfo=UTC)),
        (datetime(2027, 1, 21, 10, tzinfo=UTC), datetime(2027, 1, 21, 11, tzinfo=UTC)),
    ]


@pytest.mark.parametrize("floating", ["DTSTART", "DTEND"])
def test_busy_period_with_one_floating_end_is_left_out(floating):
    times = {"DTSTART": "20270121T100000Z", "DTEND": "20270121T110000Z"}
    times[floating] = times[floating].rstrip("Z")
    lines = [f"{name}:{time}" for name, time in times.items()]
    raw = "\r\n".join(["BEGIN:VFREEBUSY", *lines, "FBTYPE:BUSY", "END:VFREEBUSY", ""]).join(CALENDAR)
    assert busy_periods(raw) == []


def test_busy_periods_are_in_utc():
    line = "FREEBUSY;TZID=Europe/Berlin:20270120T110000/20270120T120000"
    raw = "\r\n".join(["BEGIN:VFREEBUSY", line, "END:VFREEBUSY", ""]).join(CALENDAR)
    [period] = busy_periods(raw)
    assert [(time.hour, time.utcoffset()) for time in period] == [(10, timedelta(0)), (11, timedelta(0))]


@pytest.mark.parametrize("tzid", ["Nowhere", "Europe", "../etc", "x" * 300, None])
def test_time_with_a_tzid_that_is_not_known_stays_naive(tzid):
    """Europe is a directory, for which zoneinfo raises OSError on Python 3.10 to 3.12"""
    moment = datetime(2027, 1, 20, 10)
    assert _with_zone(moment, tzid) == moment


def test_time_in_utc_stays_in_utc():
    moment = datetime(2027, 1, 20, 10, tzinfo=UTC)
    assert _with_zone(moment, "America/New_York") == moment
