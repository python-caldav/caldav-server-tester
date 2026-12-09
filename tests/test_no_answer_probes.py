"""Probes that graded a request nobody answered, one by one.

The rule is the one in ``test_no_answer_is_unknown.py``: a gateway error
(502, 504), an overloaded server (503), rate limiting (429), a stale-session
401 or a lost connection says nothing about the feature probed, so it must
give ``unknown`` - by grading it so in place, or by raising and letting
``Check.run_check`` record the rest of the check as unknown.  Any other 4xx
or 5xx is an answer and is graded as before.

These cover the handlers catching any ``Exception``, statuses that come back
as a response rather than as an error, and the calendar DELETE grading.
"""

## DISCLAIMER: those tests are AI-generated

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import (
    AuthorizationError,
    DAVError,
    DeleteError,
    NotFoundError,
    PropfindError,
    ReportError,
)

import caldav_server_tester.checks as checks_mod
from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import (
    CheckAlarmSearch,
    CheckGetCurrentUserPrincipal,
    CheckMakeDeleteCalendar,
    CheckMove,
    CheckScheduling,
    CheckSchedulingDetails,
    CheckSearch,
    PrepareCalendar,
)

from .test_comptype import _calendar, _make_check, _obj
from .test_delete_after_recreate import CAL_ID, FakeServer
from .test_delete_after_recreate import _check as _delete_check
from .test_delete_if_match import VersionedServer
from .test_delete_if_match import _run as _run_delete_if_match
from .test_move_probe import _Server as _MoveServer
from .test_sync_token_check import TestSyncTokenDeletedRdate

URL = "https://dav.example.com/p/"

NO_ANSWER = [
    ReportError("503 Service Unavailable"),
    PropfindError("502 Bad Gateway"),
    AuthorizationError(url=URL, reason="Unauthorized", status=401),
    ConnectionError("connection reset by peer"),
]
NO_ANSWER_IDS = ["503", "502", "401", "connection"]


def _checker() -> ServerQuirkChecker:
    client = Mock()
    client.features = FeatureSet()
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker.principal = Mock()
    return checker


def _recorded(checker, feature):
    """The verdict recorded for ``feature`` itself, None where there is none."""
    return checker.features_checked.dotted_feature_set_list(compact=False).get(feature)


def _claims_nothing(checker, feature) -> bool:
    verdict = _recorded(checker, feature)
    return verdict is None or verdict.get("support") == "unknown"


## --- get-current-user-principal.has-calendar ---


def _has_calendar(monkeypatch, calendars):
    monkeypatch.setattr(checks_mod.time, "sleep", lambda _s: None)
    checker = _checker()
    checker.principal.calendar.return_value.events.return_value = []
    if isinstance(calendars, BaseException):
        checker.principal.calendars.side_effect = calendars
    else:
        checker.principal.calendars.return_value = calendars
    check = CheckMakeDeleteCalendar(checker)
    check.expected_features = checker._client_obj.features
    later = []
    check._try_make_calendar = lambda cal_id, **kwargs: later.append(cal_id) or False
    check._probe_make_delete()
    assert later, "the make/delete probing stopped at the has-calendar probe"
    ## An observation, not a feature: True or False, or unknown in the
    ## support form run_check uses for what it could not find out
    return _recorded(checker, "get-current-user-principal.has-calendar")


@pytest.mark.parametrize("error", NO_ANSWER, ids=NO_ANSWER_IDS)
def test_has_calendar_without_an_answer_is_unknown(monkeypatch, error) -> None:
    assert _has_calendar(monkeypatch, error)["support"] == "unknown"


def test_has_calendar_without_a_calendar_is_false(monkeypatch) -> None:
    assert _has_calendar(monkeypatch, []) == {"value": False}


def test_has_calendar_refused_is_false(monkeypatch) -> None:
    assert _has_calendar(monkeypatch, PropfindError("403 Forbidden")) == {"value": False}


## --- the alarm fixture lookup in CheckAlarmSearch ---


def _alarm(lookup_error):
    checker = _checker()
    checker._checks_run.add(CheckSearch)
    checker.fixture_base_year = 2000
    checker.calendar = Mock()
    checker.calendar.object_by_uid.side_effect = lookup_error
    CheckAlarmSearch(checker).run_check()
    return checker.features_checked.is_supported("search.time-range.alarm", str)


@pytest.mark.parametrize("error", NO_ANSWER, ids=NO_ANSWER_IDS)
def test_alarm_fixture_lookup_without_an_answer_is_unknown(error) -> None:
    assert _alarm(error) == "unknown"


def test_alarm_fixture_missing_is_still_unsupported() -> None:
    assert _alarm(NotFoundError("404 Not Found")) == "unsupported"


## --- search.comp-type and search.comp-type.optional ---


def _failing_calendar(error, on):
    """A calendar answering ``error`` to the search ``on`` names: "todo",
    or "bare" for the one without a component type."""
    cal = _calendar(events=[_obj("VEVENT")], todos=[_obj("VTODO", 2)])
    search = cal.search.side_effect

    def failing(**kwargs):
        if on == "bare" and not any(kwargs.get(k) for k in ("event", "todo", "journal")) or kwargs.get(on):
            raise error
        return search(**kwargs)

    cal.search.side_effect = failing
    return cal


@pytest.mark.parametrize("on", ["todo", "bare"])
@pytest.mark.parametrize("probe", ["_probe_comptype", "_probe_comptype_optional"])
@pytest.mark.parametrize("error", NO_ANSWER, ids=NO_ANSWER_IDS)
def test_comptype_without_an_answer_claims_nothing(error, probe, on) -> None:
    """A 503 on one component type dropped that type as a reference, and on
    the comp-type-less search gave ``ungraceful``"""
    check = _make_check(_failing_calendar(error, on))
    feature = "search.comp-type" if probe == "_probe_comptype" else "search.comp-type.optional"
    with pytest.raises(type(error)):
        getattr(check, probe)()
    assert _claims_nothing(check.checker, feature)


def test_comptype_optional_refused_is_still_ungraceful() -> None:
    check = _make_check(_failing_calendar(ReportError("400 Bad Request"), "bare"))
    check._probe_comptype_optional()
    assert check.checker.features_checked.is_supported("search.comp-type.optional", str) == "ungraceful"


def test_comptype_with_a_client_failure_is_still_ungraceful() -> None:
    check = _make_check(_failing_calendar(ValueError("not iCalendar"), "bare"))
    check._probe_comptype_optional()
    assert check.checker.features_checked.is_supported("search.comp-type.optional", str) == "ungraceful"


## --- scheduling.mailbox and scheduling.calendar-user-address-set ---


def _scheduling(inbox=None, addresses=None):
    checker = _checker()
    checker._client_obj.supports_scheduling.return_value = True
    checker._checks_run.add(CheckGetCurrentUserPrincipal)
    principal = checker.principal
    if inbox is not None:
        principal.schedule_inbox.side_effect = inbox
    if addresses is not None:
        principal.calendar_user_address_set.side_effect = addresses
    else:
        principal.calendar_user_address_set.return_value = ["mailto:someone@example.com"]
    CheckScheduling(checker).run_check()
    CheckSchedulingDetails(checker).run_check()
    return checker


@pytest.mark.parametrize("error", NO_ANSWER, ids=NO_ANSWER_IDS)
def test_scheduling_mailbox_without_an_answer_is_unknown(error) -> None:
    checker = _scheduling(inbox=error)
    assert checker.features_checked.is_supported("scheduling.mailbox", str) == "unknown"


@pytest.mark.parametrize("error", NO_ANSWER, ids=NO_ANSWER_IDS)
def test_scheduling_address_set_without_an_answer_is_unknown(error) -> None:
    checker = _scheduling(addresses=error)
    assert checker.features_checked.is_supported("scheduling.calendar-user-address-set", str) == "unknown"


def test_scheduling_mailbox_failing_is_still_broken() -> None:
    checker = _scheduling(inbox=PropfindError("500 Internal Server Error"))
    assert checker.features_checked.is_supported("scheduling.mailbox", str) == "broken"


## --- the catch-all fallbacks that graded a lost connection "broken" ---

LOST = ConnectionError("connection reset by peer")


def _probed(check_class, feature, setup) -> str:
    checker = _checker()
    checker._checks_run.update(check_class.depends_on)
    checker.fixture_base_year = 2000
    checker.calendar = Mock()
    setup(checker)
    check_class(checker).run_check()
    return checker.features_checked.is_supported(feature, str)


def test_freebusy_query_losing_the_connection_is_unknown() -> None:
    def setup(checker):
        checker.calendar.freebusy_request.side_effect = LOST

    assert _probed(checks_mod.CheckFreeBusyQuery, "freebusy-query", setup) == "unknown"


def test_freebusy_query_failing_otherwise_is_still_broken() -> None:
    def setup(checker):
        checker.calendar.freebusy_request.side_effect = ValueError("not iCalendar")

    assert _probed(checks_mod.CheckFreeBusyQuery, "freebusy-query", setup) == "broken"


def test_schedule_tag_losing_the_connection_is_unknown() -> None:
    def setup(checker):
        checker._features_checked.set_feature("scheduling", True)
        checker._features_checked.set_feature("scheduling.calendar-user-address-set", True)
        checker.principal.get_vcal_address.return_value = "mailto:someone@example.com"
        checker.calendar.add_event.side_effect = LOST

    assert _probed(checks_mod.CheckScheduleTag, "scheduling.schedule-tag", setup) == "unknown"


def test_timezone_losing_the_connection_is_unknown() -> None:
    def setup(checker):
        checker.calendar.save_event.side_effect = LOST

    assert _probed(checks_mod.CheckTimezone, "save-load.event.timezone", setup) == "unknown"


def test_timezone_failing_otherwise_is_still_broken() -> None:
    def setup(checker):
        checker.calendar.save_event.side_effect = ValueError("not iCalendar")

    assert _probed(checks_mod.CheckTimezone, "save-load.event.timezone", setup) == "broken"


## --- statuses returned as a response ---


def _prepare() -> PrepareCalendar:
    checker = Mock()
    checker._features_checked = FeatureSet()
    checker.features_checked = checker._features_checked
    checker.debug_mode = None
    checker._client_obj = Mock()
    checker._client_obj.features = FeatureSet()
    return PrepareCalendar(checker)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_encode_at_request_answered_by_a_gateway_says_nothing(status) -> None:
    """A returned 429 was graded a miss like any other 4xx"""
    assert _prepare()._encode_at_request(lambda: Mock(status=status)) is None


def test_encode_at_request_answered_404_is_a_miss() -> None:
    assert _prepare()._encode_at_request(lambda: Mock(status=404)) is False


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_get_by_url_answered_by_a_gateway_is_unknown(status) -> None:
    check = _prepare()
    check.checker._client_obj.request.return_value = Mock(status=status)
    check._check_get_by_url(Mock())
    assert check.checker.features_checked.is_supported("save-load.get-by-url", str) == "unknown"


## --- CheckMove ---


class _FlakyMoveServer(_MoveServer):
    """A ``_MoveServer`` with a gateway in front: ``moves`` and ``gets`` are
    the statuses the gateway answers MOVEs and GETs with, one per request, in
    order (None lets the request through)."""

    def __init__(self, moves=(), gets=(), **kwargs) -> None:
        super().__init__(**kwargs)
        self.flaky = {"MOVE": list(moves), "GET": list(gets)}

    def request(self, url, method="GET", body="", headers=None):
        queue = self.flaky[method]
        if queue:
            status = queue.pop(0)
            if status is not None:
                return Mock(status=status, raw="")
        return super().request(url, method, body, headers)


def _move(server) -> FeatureSet:
    client = Mock()
    client.features = FeatureSet()
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker._checks_run.add(PrepareCalendar)
    client.principal.return_value = server.principal
    client.request.side_effect = server.request
    checker.calendar = server.cal1
    CheckMove(checker).run_check()
    return checker


MOVE_FEATURES = ("move", "move.overwrite.existing", "move.overwrite.free-name", "move.if-match")


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_a_move_answered_by_a_gateway_is_unknown(status) -> None:
    """``grade_move`` graded it ``ungraceful``"""
    checker = _move(_FlakyMoveServer(moves=[status]))
    assert all(_claims_nothing(checker, f) for f in MOVE_FEATURES)


def test_overwrite_f_onto_a_free_name_answered_by_a_gateway_is_unknown() -> None:
    """``move.overwrite.free-name`` was ``broken``"""
    checker = _move(_FlakyMoveServer(moves=[None, 503]))
    assert checker.features_checked.is_supported("move", str) == "full"
    assert _claims_nothing(checker, "move.overwrite.free-name")


def test_a_source_get_without_an_answer_is_not_still_there() -> None:
    """Bedework's source listing keeps a moved object, and the GET is what
    tells: a 503 there read as "still there", so the MOVE as a copy"""
    server = _FlakyMoveServer(gets=[503], stale_listings=True)
    checker = _move(server)
    assert _claims_nothing(checker, "move")


def test_a_failed_get_of_the_destination_is_not_overwritten() -> None:
    """``_uid_at`` read a failed GET as the destination replaced, so
    ``move.overwrite.existing`` as ``unsupported``"""
    server = _FlakyMoveServer()
    plain = server.request

    def request(url, method="GET", body="", headers=None):
        if method == "GET" and url.endswith("csc_move_event2_target.ics"):
            return Mock(status=503, raw="")
        return plain(url, method, body, headers)

    server.request = request
    checker = _move(server)
    assert checker.features_checked.is_supported("move", str) == "full"
    assert _claims_nothing(checker, "move.overwrite.existing")


def test_no_second_calendar_for_want_of_an_answer_says_so() -> None:
    server = _MoveServer()
    server.principal.make_calendar.side_effect = DAVError("503 Service Unavailable")
    checker = _move(server)
    verdict = _recorded(checker, "move")
    assert verdict["support"] == "unknown"
    assert "only one calendar" not in verdict["behaviour"]
    assert "no answer" in verdict["behaviour"]


def test_sync_token_without_a_second_calendar_for_want_of_an_answer_says_so() -> None:
    harness = TestSyncTokenDeletedRdate()
    checker = harness._checker(own=False)
    checker._client_obj.principal.return_value.make_calendar.side_effect = DAVError("503 Service Unavailable")
    features = harness._run(checker, harness._refused, harness._refused)
    verdict = features.is_supported("sync-token.deleted-rdate", dict)
    assert verdict["support"] == "unknown"
    assert "no answer" in verdict["behaviour"]


def test_no_second_calendar_refused_is_only_one_calendar() -> None:
    checker = _move(_MoveServer(second_calendar=False))
    assert "only one calendar" in _recorded(checker, "move")["behaviour"]


## --- CheckDeleteIfMatch ---


class _GoneUnreadable(VersionedServer):
    """Takes a DELETE with a stale If-Match, then answers every GET with 503"""

    def __init__(self) -> None:
        super().__init__(delete_if_match="ignored")
        self.deleted = False

    def delete(self, url, headers=None):
        response = super().delete(url, headers)
        self.deleted = self.deleted or 200 <= response.status < 300
        return response

    def request(self, url, method="GET"):
        if self.deleted:
            return self._response(503)
        return super().request(url, method)


def test_a_delete_if_match_read_back_without_an_answer_is_unknown() -> None:
    """``broken``: the stale DELETE deleted the object, read off a 503"""
    assert _run_delete_if_match(_GoneUnreadable())["support"] == "unknown"


## --- the calendar DELETE grading ---


class _UnansweredDelete(FakeServer):
    """``DAVObject.delete`` answers ``error`` ``times`` times (None: always)
    before it goes through; with ``deletes``, the DELETE takes effect anyway."""

    def __init__(self, error, times=None, deletes=False) -> None:
        super().__init__()
        self.error, self.times, self.deletes = error, times, deletes

    def delete(self, cal):
        if self.times is None or self.times > 0:
            if self.times is not None:
                self.times -= 1
            self.delete_attempts.append(cal.cal_id)
            if self.deletes:
                self._remove(cal.cal_id)
            raise self.error
        return super().delete(cal)


@pytest.fixture
def unanswered(monkeypatch):
    def make(*args, **kwargs):
        fake = _UnansweredDelete(*args, **kwargs)
        monkeypatch.setattr(checks_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(checks_mod.DAVObject, "delete", lambda cal: fake.delete(cal))
        return fake

    return make


def _delete_verdict(server):
    check, checker = _delete_check(server)
    check._try_make_calendar(cal_id=CAL_ID)
    return checker.features_checked.is_supported("delete-calendar", dict)


def test_a_delete_answered_503_until_the_timeout_is_unknown(unanswered) -> None:
    """It was ``unsupported``"""
    assert _delete_verdict(unanswered(DeleteError("503 Service Unavailable")))["support"] == "unknown"


def test_a_delete_answered_503_then_taken_is_unknown(unanswered) -> None:
    """It was ``fragile``"""
    assert _delete_verdict(unanswered(DeleteError("503 Service Unavailable"), times=1))["support"] == "unknown"


def test_a_delete_answered_504_that_took_effect_is_unknown(unanswered) -> None:
    """A gateway giving up on a DELETE the server carried out: was ``ungraceful``"""
    server = unanswered(DeleteError("504 Gateway Timeout"), times=1, deletes=True)
    assert _delete_verdict(server)["support"] == "unknown"


def test_a_delete_answered_500_then_taken_is_still_fragile(unanswered) -> None:
    """Cyrus"""
    assert _delete_verdict(unanswered(DeleteError("500 Internal Server Error"), times=1))["support"] == "fragile"


def test_a_delete_refused_until_the_timeout_is_still_unsupported(unanswered) -> None:
    assert _delete_verdict(unanswered(DeleteError("403 Forbidden")))["support"] == "unsupported"


def test_a_delete_answered_500_then_503_is_still_unsupported(unanswered) -> None:
    """The 500 is an answer; the outage after it does not take it back"""
    server = unanswered(DeleteError("500 Internal Server Error"), times=1)
    plain = server.delete

    def delete(cal):
        if server.times == 0:
            server.delete_attempts.append(cal.cal_id)
            raise DeleteError("503 Service Unavailable")
        return plain(cal)

    server.delete = delete
    assert _delete_verdict(server)["support"] == "unsupported"


def test_a_calendar_lookup_without_an_answer_after_a_failed_delete_is_not_gone(unanswered) -> None:
    """``_calendar_gone`` read a 503 on the lookup as the calendar gone, so a
    refused DELETE as one that took effect (``ungraceful``)"""
    server = unanswered(DeleteError("500 Internal Server Error"))
    calendar = server.calendar

    def unreadable(cal_id=None, name=None):
        cal = calendar(cal_id=cal_id, name=name)
        events = cal.events.side_effect

        def lookup(*args, **kwargs):
            if server.delete_attempts:
                raise ReportError("503 Service Unavailable")
            return events(*args, **kwargs)

        cal.events.side_effect = lookup
        return cal

    server.calendar = unreadable
    assert _delete_verdict(server)["support"] == "unknown"


class _ScriptedDelete(FakeServer):
    """``DAVObject.delete`` follows ``script``, one entry per DELETE: an
    exception to raise, ``("deletes", exception)`` to delete and raise all
    the same, or None for a DELETE that goes through.  The last entry
    repeats."""

    def __init__(self, *script) -> None:
        super().__init__()
        self.script = list(script)

    def delete(self, cal):
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if step is None:
            return super().delete(cal)
        self.delete_attempts.append(cal.cal_id)
        if isinstance(step, tuple):
            self._remove(cal.cal_id)
            step = step[1]
        raise step


@pytest.fixture
def scripted(monkeypatch):
    def make(*script):
        fake = _ScriptedDelete(*script)
        monkeypatch.setattr(checks_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(checks_mod.DAVObject, "delete", lambda cal: fake.delete(cal))
        return fake

    return make


def test_an_answered_error_after_an_outage_is_the_one_cited(scripted) -> None:
    """The DELETE answered 503, a retry 500 while deleting: ungraceful, for the 500"""
    server = scripted(DeleteError("503 Service Unavailable"), ("deletes", DeleteError("500 Internal Server Error")))
    verdict = _delete_verdict(server)
    assert verdict["support"] == "ungraceful"
    assert "500" in verdict["behaviour"]
    assert "503" not in verdict["behaviour"]


def test_a_fragile_delete_cites_the_answered_error(scripted) -> None:
    server = scripted(DeleteError("503 Service Unavailable"), DeleteError("500 Internal Server Error"), None)
    verdict = _delete_verdict(server)
    assert verdict["support"] == "fragile"
    assert "500" in verdict["behaviour"]
    assert "503" not in verdict["behaviour"]


def test_a_delete_losing_the_connection_until_the_timeout_is_unknown(scripted) -> None:
    """A lost connection ended the check every other check depends on"""
    assert _delete_verdict(scripted(ConnectionError("connection reset by peer")))["support"] == "unknown"


def test_a_delete_losing_the_connection_then_taken_is_unknown(scripted) -> None:
    server = scripted(ConnectionError("connection reset by peer"), None)
    assert _delete_verdict(server)["support"] == "unknown"
    assert server.existing == set()


def test_a_lookup_losing_the_connection_after_a_failed_delete_is_not_gone(unanswered) -> None:
    server = unanswered(DeleteError("500 Internal Server Error"))
    calendar = server.calendar

    def unreachable(cal_id=None, name=None):
        cal = calendar(cal_id=cal_id, name=name)
        events = cal.events.side_effect

        def lookup(*args, **kwargs):
            if server.delete_attempts:
                raise ConnectionError("connection reset by peer")
            return events(*args, **kwargs)

        cal.events.side_effect = lookup
        return cal

    server.calendar = unreachable
    assert _delete_verdict(server)["support"] == "unknown"


def test_a_clean_delete_looked_up_without_a_connection_is_taken_at_its_word(scripted) -> None:
    server = scripted(None)
    calendar = server.calendar

    def unreachable(cal_id=None, name=None):
        cal = calendar(cal_id=cal_id, name=name)
        events = cal.events.side_effect

        def lookup(*args, **kwargs):
            if cal_id in server.deleted:
                raise ConnectionError("connection reset by peer")
            return events(*args, **kwargs)

        cal.events.side_effect = lookup
        return cal

    server.calendar = unreachable
    assert _delete_verdict(server)["support"] == "full"


## --- the helpers ---


def test_require_answer_returns_a_client_failure() -> None:
    """A handler catching any Exception passes it what the client failed on"""
    error = ValueError("not iCalendar")
    assert checks_mod.require_answer(error) is error


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_a_returned_gateway_status_is_raised(status) -> None:
    with pytest.raises(DAVError) as raised:
        checks_mod.require_answered_status(status, "GET")
    assert raised.value.status == status
    assert checks_mod.unanswered(raised.value)


@pytest.mark.parametrize("status", [200, 404, 412, 500, 501])
def test_a_returned_answer_is_returned(status) -> None:
    assert checks_mod.require_answered_status(status, "GET") == status


def test_no_second_calendar_tells_an_outage_from_a_refusal() -> None:
    assert "only one calendar" in checks_mod.no_second_calendar(DAVError("403 Forbidden"))
    assert "no answer" in checks_mod.no_second_calendar(DAVError("503 Service Unavailable"))


## --- the task and journal fixtures in a calendar of their own ---


def _fixture_after(component, first_error):
    """The task or journal fixture setup where the first save, to the event
    calendar, raises ``first_error`` and the one to a calendar of its own
    goes through"""
    checker = _checker()
    checker.fixture_base_year = 2000
    check = PrepareCalendar(checker)
    check.expected_features = checker._client_obj.features
    add_if_not_existing = Mock(side_effect=[first_error, Mock()])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(check, "_own_calendar", Mock(side_effect=NotFoundError("404 Not Found")))
        if component == "VTODO":
            check._prepare_task_calendar("csc_cal", "csc", add_if_not_existing)
        else:
            check._prepare_journal_calendar("csc_cal", "csc", add_if_not_existing)
    return checker


MIXED = [("VTODO", "save-load.todo"), ("VJOURNAL", "save-load.journal")]


@pytest.mark.parametrize(("component", "feature"), MIXED)
@pytest.mark.parametrize("error", NO_ANSWER, ids=NO_ANSWER_IDS)
def test_mixed_calendar_without_an_answer_is_unknown(component, feature, error) -> None:
    """A 503 on the save to the event calendar was read as "not there", so
    the mixed calendar as unsupported"""
    checker = _fixture_after(component, error)
    assert checker.features_checked.is_supported(feature, str) == "full"
    assert _recorded(checker, f"{feature}.mixed-calendar")["support"] == "unknown"


@pytest.mark.parametrize(("component", "feature"), MIXED)
def test_mixed_calendar_refused_is_still_unsupported(component, feature) -> None:
    checker = _fixture_after(component, ReportError("403 Forbidden"))
    assert checker.features_checked.is_supported(f"{feature}.mixed-calendar", str) == "unsupported"


## --- delete.if-match, read back with an error ---


class _ReadBack(VersionedServer):
    """Takes a DELETE with a stale If-Match, then answers every GET with ``status``"""

    def __init__(self, status) -> None:
        super().__init__(delete_if_match="ignored")
        self.status, self.deleted = status, False

    def delete(self, url, headers=None):
        response = super().delete(url, headers)
        self.deleted = self.deleted or 200 <= response.status < 300
        return response

    def request(self, url, method="GET"):
        return self._response(self.status) if self.deleted else super().request(url, method)


@pytest.mark.parametrize("status", [403, 500])
def test_a_delete_if_match_read_back_refused_is_unknown(status) -> None:
    """Only a 404 or 410 shows the object deleted"""
    assert _run_delete_if_match(_ReadBack(status))["support"] == "unknown"


@pytest.mark.parametrize("status", [404, 410])
def test_a_delete_if_match_read_back_missing_is_broken(status) -> None:
    assert _run_delete_if_match(_ReadBack(status))["support"] == "broken"


## --- a calendar lookup answered with an error after a failing DELETE ---


def _lookup_answering(server, error):
    """Every lookup of a calendar, once a DELETE was tried, raises ``error``"""
    calendar = server.calendar

    def answering(cal_id=None, name=None):
        cal = calendar(cal_id=cal_id, name=name)
        events = cal.events.side_effect

        def lookup(*args, **kwargs):
            if server.delete_attempts:
                raise error
            return events(*args, **kwargs)

        cal.events.side_effect = lookup
        return cal

    server.calendar = answering


@pytest.mark.parametrize(
    "error",
    [ReportError("500 Internal Server Error"), AuthorizationError(url=URL, reason="Forbidden")],
    ids=["500", "403"],
)
def test_a_lookup_refused_after_a_failed_delete_is_not_gone(unanswered, error) -> None:
    """Only the answer a missing calendar gets shows it gone: a refused DELETE
    was graded as one that took effect (ungraceful)"""
    server = unanswered(DeleteError("500 Internal Server Error"))
    _lookup_answering(server, error)
    assert _delete_verdict(server)["support"] == "unknown"


class _ForbiddingServer(FakeServer):
    """A server answering 403 for a calendar that is not there (Robur)"""

    def calendar(self, cal_id=None, name=None):
        cal = super().calendar(cal_id=cal_id, name=name)
        events = cal.events.side_effect

        def lookup(*args, **kwargs):
            try:
                return events(*args, **kwargs)
            except NotFoundError:
                raise AuthorizationError(url=URL, reason="Forbidden") from None

        cal.events.side_effect = lookup
        return cal


def test_a_403_shows_a_calendar_gone_where_a_missing_one_gets_403(monkeypatch) -> None:
    server = _ForbiddingServer(errors_but_deletes=True)
    monkeypatch.setattr(checks_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(checks_mod.DAVObject, "delete", lambda cal: server.delete(cal))
    check, checker = _delete_check(server)
    check._probe_make_delete()
    verdict = checker.features_checked.is_supported("delete-calendar", dict)
    assert verdict["support"] == "ungraceful"
