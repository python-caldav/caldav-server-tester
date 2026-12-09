"""CheckCalendarProperties must leave the calendar's properties as it found them.

The probe works by *writing* calendar-color and calendar-order.  With
--caldav-calendar pointing at a real calendar (the documented mode for servers
without MKCALENDAR) an unrestored probe silently repaints the user's production
calendar, which is exactly what the rest of this tool works to avoid.
"""

from unittest.mock import Mock

from caldav.compatibility_hints import FeatureSet
from caldav.elements import ical

from caldav_server_tester.checks import CheckCalendarProperties

from .fake_proppatch import removing


def _make_checker(stored: dict) -> tuple[Mock, dict, list]:
    """A calendar whose property store starts at `stored`; returns the write log."""
    writes: list[tuple[str, str]] = []

    def set_properties(elements):
        for el in elements:
            stored[el.tag] = el.value
            writes.append((el.tag, el.value))

    def get_properties(elements):
        return {el.tag: stored.get(el.tag) for el in elements}

    cal = Mock()
    cal.set_properties.side_effect = set_properties
    cal.get_properties.side_effect = get_properties
    cal.client.proppatch.side_effect = removing(stored)

    checker = Mock()
    checker._features_checked = FeatureSet()
    checker.debug_mode = None
    checker._client_obj = Mock()
    checker.expected_features = FeatureSet()
    checker.calendar = cal
    return checker, stored, writes


class TestPropertiesAreRestored:
    def test_original_values_are_put_back(self) -> None:
        original = {ical.CalendarColor.tag: "#123456FF", ical.CalendarOrder.tag: "7"}
        checker, stored, _ = _make_checker(dict(original))
        CheckCalendarProperties(checker)._run_check()
        assert stored == original

    def test_probe_still_reports_full_on_a_conformant_server(self) -> None:
        checker, _, _ = _make_checker({ical.CalendarColor.tag: "#123456FF", ical.CalendarOrder.tag: "7"})
        CheckCalendarProperties(checker)._run_check()
        assert checker._features_checked.is_supported("calendar-order") is True

    def test_a_calendar_with_no_such_properties_keeps_no_probe_value(self) -> None:
        """Nothing was set before, so no probe value may be left behind.

        Clearing a property means PROPPATCHing an empty value, so "absent" and
        "empty" are both acceptable end states; a probe colour is not.
        """
        checker, stored, _ = _make_checker({})
        CheckCalendarProperties(checker)._run_check()
        assert all(v in (None, "") for v in stored.values()), stored
        assert "green" not in stored.values() and "34" not in stored.values()

    def test_restore_happens_even_when_the_server_errors_mid_probe(self) -> None:
        from caldav.lib.error import DAVError

        original = {ical.CalendarColor.tag: "#123456FF", ical.CalendarOrder.tag: "7"}
        stored = dict(original)
        calls = {"n": 0}

        def set_properties(elements):
            calls["n"] += 1
            if calls["n"] == 2:
                raise DAVError("403 Forbidden")
            for el in elements:
                stored[el.tag] = el.value

        cal = Mock()
        cal.set_properties.side_effect = set_properties
        cal.get_properties.side_effect = lambda els: {el.tag: stored.get(el.tag) for el in els}

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker.debug_mode = None
        checker._client_obj = Mock()
        checker.expected_features = FeatureSet()
        checker.calendar = cal

        CheckCalendarProperties(checker)._run_check()
        assert stored[ical.CalendarColor.tag] == original[ical.CalendarColor.tag]


class TestWhatCannotBePutBackIsNotTouched:
    """--caldav-calendar may name the user's own calendar: a property it had
    goes back as it was, and one it lacked is removed again - not left
    behind as an empty value, which some clients read as a colour."""

    @staticmethod
    def _removing(checker, stored) -> list:
        removed: list = []
        checker.calendar.client.proppatch.side_effect = removing(stored, removed)
        return removed

    def test_an_absent_property_is_removed_again(self) -> None:
        checker, stored, writes = _make_checker({})
        removed = self._removing(checker, stored)
        CheckCalendarProperties(checker)._run_check()
        assert ical.CalendarColor.tag not in stored and ical.CalendarOrder.tag not in stored
        assert set(removed) == {ical.CalendarColor.tag, ical.CalendarOrder.tag}
        assert not [w for w in writes if w[1] == ""]

    def test_a_value_that_cannot_be_read_is_not_overwritten(self) -> None:
        from caldav.lib.error import DAVError

        checker, stored, writes = _make_checker({ical.CalendarColor.tag: "#123456FF", ical.CalendarOrder.tag: "7"})
        checker.calendar.get_properties.side_effect = DAVError("500 Internal Server Error")
        CheckCalendarProperties(checker)._run_check()
        assert writes == []
        assert checker._features_checked.is_supported("calendar-color", str) == "unknown"


def test_a_stale_read_after_a_restore_is_not_taken_for_the_original() -> None:
    """calendar-color and calendar-color.name probe the same property.  On a
    server applying a PROPPATCH late, the second probe used to read the first
    one's probe value as the original - and put that back."""
    original = "#123456FF"
    checker, stored, writes = _make_checker({ical.CalendarColor.tag: original, ical.CalendarOrder.tag: "7"})
    get_properties = checker.calendar.get_properties.side_effect
    stale = {"pending": False}

    def set_properties(elements):
        for el in elements:
            if el.tag == ical.CalendarColor.tag and el.value == original:
                ## the restore lands, but the next read still has the old value
                stale["pending"] = True
            stored[el.tag] = el.value
            writes.append((el.tag, el.value))

    def lagging(elements):
        answer = get_properties(elements)
        if stale["pending"] and ical.CalendarColor.tag in answer:
            stale["pending"] = False
            return {**answer, ical.CalendarColor.tag: "#00FF00FF"}
        return answer

    checker.calendar.set_properties.side_effect = set_properties
    checker.calendar.get_properties.side_effect = lagging
    CheckCalendarProperties(checker)._run_check()
    assert stored[ical.CalendarColor.tag] == original
