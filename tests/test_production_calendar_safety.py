"""The guarantee USAGE.md gives for running against a real calendar.

With ``--caldav-calendar`` the tool writes into a calendar that holds the
user's own data.  What it deletes is told apart from that data by two marks
only: every object it stores has a UID starting with ``csc_``, and every
calendar it makes has an id or name the probe-calendar sweep recognises.

Neither mark can be proven for every write a probe could make against every
server.  What is pinned here:

- the UIDs of every write the probes reach when run against a recording
  mock (TestEveryUidOnTheWire) - most of them, but not the writes behind an
  answer the mock cannot give;
- the literal UIDs and calendar ids in the probe module's source, found by
  a scan of its syntax tree - a UID or id computed some other way escapes it;
- that a calendar the user named is never treated as the tool's own, and
  that the auto-create probe deletes only a calendar provably its own.

The pins that live elsewhere: cleanup() and the stale-fixture sweep
(test_checks_with_mocks.TestCleanupDoesNotDeleteUserData), the probe-calendar
sweep (test_purge_probe_calendars), the property restores
(test_calendar_properties_restore, test_proppatch_delay_probe), the inbox
(test_inbox_delivery_cleanup) and Ctrl-C, SIGTERM and SIGHUP
(test_cli.TestRunLifecycle).
"""

## DISCLAIMER: those tests are AI-generated, and haven't been reviewed

import ast
import inspect
from unittest.mock import Mock, patch

import pytest
from caldav.collection import Calendar
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import DAVError

import caldav_server_tester.checks as checks_mod
from caldav_server_tester.checker import ServerQuirkChecker, _matches_probe_shape
from caldav_server_tester.checks import PrepareCalendar

SOURCE = ast.parse(inspect.getsource(checks_mod))

## Names a probe gives the objects it stores; the object's UID or its
## resource name, which a raw DELETE addresses
UID_NAMES = {"UID", "UIDS", "NAMES", "GONE", "SHORT_LIVED", "AGAIN", "PRESENT", "ABSENT", "AT"}
CALENDAR_NAMES = {"CALENDAR_ID", "OWN_CALENDAR"}


def _strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        for element in node.elts:
            yield from _strings(element)


def _leading_text(node):
    """The literal start of a string or f-string, None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
        return node.values[0].value
    return None


def _assigned(names_match):
    for node in ast.walk(SOURCE):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and names_match(target.id):
                    yield target.id, list(_strings(node.value))


def test_every_uid_constant_is_csc_prefixed() -> None:
    found = list(_assigned(lambda name: name in UID_NAMES or name.endswith(("_UID", "_UIDS"))))
    assert len(found) > 40, "the scan no longer finds the probes' UIDs"
    wrong = {name: values for name, values in found if any(not v.startswith("csc_") for v in values)}
    assert not wrong


def test_every_literal_uid_argument_is_csc_prefixed() -> None:
    literals = []
    for node in ast.walk(SOURCE):
        if isinstance(node, ast.keyword) and node.arg == "uid":
            text = _leading_text(node.value)
            if text is not None:
                literals.append(text)
    assert len(literals) > 20
    assert not [text for text in literals if not text.startswith("csc_")]


def test_every_literal_uid_in_icalendar_text_is_csc_prefixed() -> None:
    """Probes that send iCalendar text write the UID line themselves."""
    wrong = []
    in_fstrings = {id(part) for node in ast.walk(SOURCE) if isinstance(node, ast.JoinedStr) for part in node.values}
    for node in ast.walk(SOURCE):
        if isinstance(node, ast.JoinedStr):
            parts = node.values
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in in_fstrings:
            parts = [node]
        else:
            continue
        for i, part in enumerate(parts):
            if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                continue
            for line in part.value.splitlines():
                if not line.startswith("UID:"):
                    continue
                rest = line[len("UID:") :]
                ## UID:{uid} - the value comes from a name checked above
                if not rest and i + 1 < len(parts) and isinstance(parts[i + 1], ast.FormattedValue):
                    continue
                ## a regular expression reading a UID back
                if rest.startswith("("):
                    continue
                if not rest.startswith("csc_"):
                    wrong.append(line)
    assert not wrong


def test_every_calendar_the_probes_make_is_one_the_sweep_recognises() -> None:
    """A calendar left behind by a crash is removed by the next run's sweep
    only if its id has the shape of the tool's own; a calendar the user made
    never has it."""
    found = list(_assigned(lambda name: name in CALENDAR_NAMES or name.endswith("_CAL_ID")))
    literals = []
    for node in ast.walk(SOURCE):
        if isinstance(node, ast.keyword) and node.arg in ("cal_id", "name"):
            text = _leading_text(node.value)
            if text is not None:
                literals.append(text)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "second_calendar" and node.args:
            text = _leading_text(node.args[0])
            if text is not None:
                literals.append(text)
    assert len(found) > 5 and len(literals) > 3
    wrong = [v for _, values in found for v in values if not _matches_probe_shape(v)]
    wrong += [text for text in literals if not _matches_probe_shape(text)]
    assert not wrong


def test_a_testcalendar_id_is_always_followed_by_a_uuid() -> None:
    """The sweep recognises testcalendar-<uuid4> only, so a real calendar
    called testcalendar-2019 is safe; every such id a probe builds must have
    the uuid, or its leftovers are never swept."""
    built = []
    for node in ast.walk(SOURCE):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            text = _leading_text(node.left)
            if text is not None and text.startswith("testcalendar"):
                built.append(ast.unparse(node))
        elif isinstance(node, ast.JoinedStr):
            text = _leading_text(node)
            if text is not None and text.startswith("testcalendar"):
                built.append(ast.unparse(node))
    assert built, "the scan no longer finds the free-namespace probe's ids"
    assert all(b == "'testcalendar-' + str(uuid.uuid4())" for b in built), built


class TestTheCalendarTheUserNamed:
    NAME = "Personal"

    def _checker(self):
        client = Mock()
        client.features = FeatureSet()
        checker = ServerQuirkChecker(client, debug_mode=None)
        checker.principal = Mock()
        checker._features_checked.copy_feature_set(
            {"create-calendar": {"support": "full"}, "delete-calendar": {"support": "full"}}, collapse=False
        )
        return checker

    def test_is_found_by_name_and_not_recorded_as_ours(self) -> None:
        checker = self._checker()
        personal = Mock(spec=Calendar)
        checker.principal.calendar.return_value = personal
        PrepareCalendar(checker)._find_or_create_calendar(
            checks_mod.TEST_CALENDAR_CAL_ID, self.NAME, {"name": self.NAME}
        )
        checker.principal.calendar.assert_called_once_with(name=self.NAME)
        checker.principal.make_calendar.assert_not_called()
        assert checker.calendar is personal
        assert checker.calendar_was_created is False

    def test_survives_a_full_cleanup_with_its_own_data(self) -> None:
        """cleanup() then purges csc_ objects only, and the sweep spares the
        calendar even where its name looks like one of the tool's."""
        checker = self._checker()
        personal = Mock(spec=Calendar)
        personal.url = "https://dav.example.invalid/alice/csc-personal/"
        personal.get_display_name.return_value = "csc-personal"
        theirs, ours = Mock(), Mock()
        theirs.icalendar_component.get.return_value = "040000008200E00074C5B7101A82E008"
        ours.icalendar_component.get.return_value = "csc_simple_event1"
        personal.get_objects.return_value = [theirs, ours]
        checker.principal.calendars.return_value = [personal]
        checker.calendar = checker.tasklist = checker.journallist = personal
        checker.calendar_was_created = False
        checker.extra_principals = []

        with patch.object(checks_mod, "url_object", side_effect=DAVError("404")):
            checker.cleanup(force=True)

        personal.delete.assert_not_called()
        theirs.delete.assert_not_called()
        ours.delete.assert_called_once()

    def test_cleanup_only_deletes_no_calendar_and_no_data_of_the_user(self) -> None:
        checker = self._checker()
        personal = Mock(spec=Calendar)
        personal.get_display_name.return_value = self.NAME
        theirs, ours = Mock(), Mock()
        theirs.icalendar_component.get.return_value = "dentist"
        ours.icalendar_component.get.return_value = "csc_simple_event1"
        personal.get_objects.return_value = [theirs, ours]
        checker.principal.calendar.side_effect = DAVError("404 Not Found")
        checker.principal.calendars.return_value = [personal]

        with patch.object(checks_mod, "url_object", side_effect=DAVError("404")):
            removed, errors = checker.cleanup_test_data(calendar_name=self.NAME)

        assert (removed, errors) == (1, 0)
        personal.delete.assert_not_called()
        theirs.delete.assert_not_called()


@pytest.mark.parametrize("prefix", ["csc_", "csc-", "caldav-server-checker"])
def test_user_calendars_without_the_marks_are_not_probe_calendars(prefix) -> None:
    """What the sweep counts as the tool's, and so what USAGE.md has to warn about."""
    assert _matches_probe_shape(prefix + "anything")
    for name in ("Personal", "Work", "testcalendar-2019", "csc", "CSC_holidays"):
        assert not _matches_probe_shape(name)


class TestAutoCreatedCalendarRemoval:
    """The create-calendar.auto probe looks up a calendar that should not
    exist.  What answers may be one the server just made - or, on a server
    mapping unknown paths onto an existing calendar, one of the user's.  It
    is deleted only when it is provably the tool's: listed under the probe's
    own cal_id, and empty."""

    HOME = "https://dav.example.invalid/alice/"

    def _check(self, listed, objects):
        from caldav_server_tester.checks import CheckMakeDeleteCalendar

        checker = Mock()
        check = CheckMakeDeleteCalendar(checker)
        cal = Mock()
        cal.url = self.HOME + CheckMakeDeleteCalendar.AUTO_CREATE_CAL_ID + "/"
        cal.get_objects.return_value = objects
        other = Mock()
        other.url = self.HOME + "personal/"
        checker.principal.calendars.return_value = [other, cal] if listed else [other]
        check._remove_auto_created(cal)
        return cal

    def test_an_empty_calendar_listed_under_the_probe_id_is_deleted(self) -> None:
        self._check(listed=True, objects=[]).delete.assert_called_once()

    def test_a_calendar_with_objects_in_it_is_kept(self) -> None:
        self._check(listed=True, objects=[Mock()]).delete.assert_not_called()

    def test_a_calendar_not_listed_under_the_probe_id_is_kept(self) -> None:
        self._check(listed=False, objects=[]).delete.assert_not_called()

    def test_a_calendar_that_cannot_be_listed_is_kept(self) -> None:
        from caldav_server_tester.checks import CheckMakeDeleteCalendar

        checker = Mock()
        checker.principal.calendars.side_effect = DAVError("500")
        cal = Mock()
        cal.url = self.HOME + CheckMakeDeleteCalendar.AUTO_CREATE_CAL_ID + "/"
        cal.get_objects.return_value = []
        CheckMakeDeleteCalendar(checker)._remove_auto_created(cal)
        cal.delete.assert_not_called()


class _FakeTime:
    """time for the probe module: sleeping moves the clock, so every poll
    and timeout runs out at once."""

    def __init__(self):
        import time as real

        self.now = real.time()

    def sleep(self, seconds):
        self.now += max(seconds, 0.001)

    def monotonic(self):
        self.now += 0.001
        return self.now

    def time(self):
        return self.monotonic()


def _uids_in(text):
    text = text.decode() if isinstance(text, bytes) else str(text)
    text = text.replace("\r\n ", "").replace("\n ", "")
    return [line[4:].strip() for line in text.splitlines() if line.startswith("UID:")]


def _uids_of_call(largs, kwargs):
    """What a save call puts on the wire, as UIDs; [None] where it sends no
    UID at all, and the library would make up a random one."""
    for value in [*largs, kwargs.get("ical"), kwargs.get("data")]:
        if hasattr(value, "to_ical"):
            value = value.to_ical()
        if isinstance(value, (str, bytes)) and "BEGIN:" in (value.decode() if isinstance(value, bytes) else value):
            return _uids_in(value) or [None]
    return [kwargs.get("uid")]


class TestEveryUidOnTheWire:
    """Run every probe against a recording mock and collect what it stores.

    The mock answers nothing a probe can grade, so most probes stop early, at
    the first answer they cannot read - but a probe writes before it reads,
    and its writes are what this collects, over two runs (calendars listing
    nothing, and listings no probe can read): every save through the calendar
    API, every raw PUT and every CalendarObjectResource.save().  It pins the
    UIDs of the writes the probes reach this way, not of every write a probe
    could make against a real server; the static scans above cover the
    rest as far as literal UIDs go.
    """

    SAVE_METHODS = (
        "save_object",
        "add_object",
        "save_event",
        "add_event",
        "save_todo",
        "add_todo",
        "save_journal",
        "add_journal",
        "save_with_invites",
    )

    @pytest.fixture(scope="class")
    @classmethod
    def written(cls):
        import contextlib
        import logging

        from caldav.calendarobjectresource import CalendarObjectResource

        import caldav_server_tester.checks_base as base_mod
        from caldav_server_tester.checks_base import Check

        seen = []
        current = ["setup"]

        def run(empty_listings):
            def calendar(name):
                cal = Mock()
                cal.url = f"https://dav.example.invalid/alice/{name}/"
                cal.client = client
                for method in cls.SAVE_METHODS:

                    def save(*largs, _method=method, **kwargs):
                        seen.extend((current[0], _method, uid) for uid in _uids_of_call(largs, kwargs))
                        return Mock()

                    getattr(cal, method).side_effect = save

                def by_uid(uid, *largs, **kwargs):
                    ## what an earlier probe stored, as the server would hand it back
                    found = Mock()
                    found.data = f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:{uid}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
                    return found

                for method in ("event_by_uid", "todo_by_uid", "journal_by_uid", "object_by_uid"):
                    getattr(cal, method).side_effect = by_uid
                if empty_listings:
                    for method in ("search", "events", "todos", "journals", "get_objects", "get_events", "children"):
                        getattr(cal, method).return_value = []
                return cal

            def put(url, body, *largs, **kwargs):
                seen.extend((current[0], "PUT", uid) for uid in _uids_in(body) or [None])
                return Mock(status=201, headers={})

            def request(url, method="GET", body="", *largs, **kwargs):
                if str(method).upper() == "PUT":
                    return put(url, body)
                return Mock(status=207, headers={}, raw="")

            def object_save(obj, *largs, **kwargs):
                seen.extend((current[0], "save()", uid) for uid in _uids_in(obj.data or "") or [None])
                return obj

            client = Mock()
            client.features = FeatureSet()
            client.put.side_effect = put
            client.request.side_effect = request
            checker = ServerQuirkChecker(client, debug_mode=None)
            checker.expected_features.set_feature("test-calendar.compatibility-tests", {"name": "Personal"})
            personal, second = calendar("personal"), calendar("second")
            principal = Mock()
            principal.calendar.return_value = personal
            principal.calendars.return_value = [personal]
            principal.make_calendar.return_value = second
            principal.client = client
            attendee = Mock()
            attendee.calendars.return_value = [second]
            attendee.make_calendar.return_value = second
            attendee.client = client
            checker.principal = principal
            checker.extra_principals = [attendee]
            client.principal.return_value = principal
            checker.calendar = checker.tasklist = checker.journallist = personal
            checker.calendar_was_created = False
            checker.fixture_base_year = 2027

            fake_time = _FakeTime()
            classes = [
                found
                for _, found in inspect.getmembers(checks_mod, inspect.isclass)
                if found.__module__ == checks_mod.__name__ and issubclass(found, Check) and found is not Check
            ]
            with (
                patch.object(checks_mod, "time", fake_time),
                patch.object(base_mod, "time", fake_time),
                patch.object(CalendarObjectResource, "save", object_save),
                patch.object(logging, "warning"),
                patch.object(logging, "error"),
            ):
                for probe in classes:
                    current[0] = probe.__name__
                    with contextlib.suppress(Exception):
                        probe(checker)._run_check()

        ## Empty listings take the setup through to its fixtures; listings
        ## the probes cannot read take some others further
        run(empty_listings=True)
        run(empty_listings=False)
        return seen

    def test_the_probes_reach_their_writes(self, written) -> None:
        """A floor, so the pin cannot go hollow: 42 probes and 161 writes when written."""
        probes = {probe for probe, _, _ in written}
        assert "PrepareCalendar" in probes
        assert len(probes) >= 35 and len(written) >= 120, "the mock no longer lets the probes get as far"

    def test_every_uid_written_is_csc_prefixed(self, written) -> None:
        wrong = sorted({w for w in written if not str(w[-1]).startswith("csc_")}, key=str)
        assert not wrong
