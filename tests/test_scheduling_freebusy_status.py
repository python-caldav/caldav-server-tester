#!/usr/bin/env python
"""A free-busy request through the schedule outbox that raises nothing may
still give no busy time: RFC 6638 section 5 answers each recipient with a
request-status, in a 200, and some servers answer 2.0 with an empty VFREEBUSY
for a user who is busy.  The answers below were given by the servers named,
cut down to what caldav reads, and go through caldav's own parser."""

import re
from contextlib import contextmanager, suppress
from unittest.mock import Mock, patch

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import AuthorizationError, DAVError, NotFoundError
from caldav.response import DAVResponse

import caldav_server_tester.checks as checks_mod
from caldav_server_tester.checks import CheckFreeBusyQueryRFC6638

OWN = "scheduling.freebusy-query"
OTHER = "scheduling.freebusy-query.other"
USER1 = "mailto:user1@example.com"
USER2 = "mailto:user2@example.com"
SUCCESS = "2.0;Success"


def _schedule_response(address, status, periods=None):
    """The answer for one recipient, with a VFREEBUSY unless ``periods`` is None"""
    data = ""
    if periods is not None:
        lines = "".join(f"FREEBUSY:{period}\n" for period in periods)
        data = (
            "<C:calendar-data>BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//example//EN\nMETHOD:REPLY\n"
            "BEGIN:VFREEBUSY\nUID:974b19de\nDTSTAMP:20261229T153433Z\nDTSTART:20270109T000000Z\n"
            f"DTEND:20270123T000000Z\nORGANIZER:{USER1}\nATTENDEE:{address}\n{lines}"
            "END:VFREEBUSY\nEND:VCALENDAR\n</C:calendar-data>"
        )
    return _body(
        f"<C:response><C:recipient><D:href>{address}</D:href></C:recipient>"
        f"<C:request-status>{status}</C:request-status>{data}</C:response>"
    )


def _body(responses=""):
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<C:schedule-response xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        f"{responses}</C:schedule-response>"
    )


## How a server answers, given the address asked for and the busy periods of
## that user: a body, or an error to raise


def busy(address, periods):
    return _schedule_response(address, SUCCESS, periods)


def empty(address, periods):
    return _schedule_response(address, SUCCESS, [])


def no_recipient(address, periods):
    return _body()


def status(text, data=False):
    return lambda address, periods: _schedule_response(address, text, periods if data else None)


def http(code, body="<html><body>Error</body></html>"):
    """An HTTP status caldav does not raise for, with a page for a body"""
    return lambda address, periods: (code, body)


def raises(exc):
    return lambda address, periods: exc


class Server:
    """Two users with a calendar each.  ``own`` answers a user asking for the
    own busy time, ``other`` user 1 asking for user 2.  ``lag`` is the number
    of seconds before a stored event shows, ``already`` what each user is busy
    with beforehand."""

    def __init__(
        self,
        own=busy,
        other=busy,
        lag=0,
        already=(),
        users=2,
        refuse_calendar=False,
        refuse_event=False,
        counts=True,
        addresses=(USER1, USER2),
        proppatch_error=None,
        lost_answer=None,
        keeps_calendars=False,
    ):
        self.own, self.other, self.lag, self.already = own, other, lag, list(already)
        self.refuse_calendar, self.refuse_event, self.counts = refuse_calendar, refuse_event, counts
        ## lost_answer: raised once an event is stored; keeps_calendars: a
        ## calendar cannot be deleted
        self.proppatch_error, self.lost_answer = proppatch_error, lost_answer
        self.keeps_calendars = keeps_calendars
        self.now = 0
        self.asked = []
        self.responses = []
        self.stored = {address: [] for address in addresses}  ## events there now
        self.written = {address: [] for address in addresses}  ## all events ever stored
        self.calendars = []
        self.principals = [self._principal(address) for address in addresses][:users]

    def _principal(self, address):
        principal = Mock(name=address)
        principal.get_vcal_address.return_value = address
        principal.freebusy_request.side_effect = lambda start, end, attendees: self._ask(address, start, end, attendees)
        principal.address = address
        return principal

    def _ask(self, asker, start, end, attendees):
        [asked] = attendees
        self.asked.append((asker, asked))
        periods = list(self.already)
        for since, period in self.stored[asked]:
            if self.counts and self.now >= since + self.lag:
                periods.append(period)
        assert all(f"{start:%Y%m%dT%H%M%SZ}" <= period <= f"{end:%Y%m%dT%H%M%SZ}" for period in periods)
        answer = (self.own if asker == asked else self.other)(asked, periods)
        if isinstance(answer, Exception):
            raise answer
        code, answer = answer if isinstance(answer, tuple) else (200, answer)
        response = DAVResponse.from_bytes(answer.encode(), status_code=code)
        self.responses.append(response)
        return response._parse_scheduling_response_objects(parent=Mock())

    def calendar(self, address):
        cal = Mock()
        cal.owner, cal.deleted = address, False
        mine, by_uid = [], {}

        def add_event(ical):
            if self.refuse_event:
                raise DAVError("403 Forbidden")
            assert re.search(r"\r\nUID:csc_", ical)
            start, end = (re.search(rf"\r\n{name}:(\S+)\r\n", ical).group(1) for name in ("DTSTART", "DTEND"))
            entry = (self.now, f"{start}/{end}")
            self.written[address].append(entry)
            self.stored[address].append(entry)
            mine.append(entry)

            def delete():
                self.stored[address].remove(entry)
                mine.remove(entry)

            by_uid[re.search(r"\r\nUID:(\S+)\r\n", ical).group(1)] = Mock(delete=Mock(side_effect=delete))
            if self.lost_answer:
                raise self.lost_answer
            return next(iter(by_uid.values()))

        def object_by_uid(uid):
            if uid not in by_uid or not mine:
                raise NotFoundError(uid)
            return by_uid[uid]

        def delete():
            if self.keeps_calendars:
                raise DAVError("403 Forbidden")
            cal.deleted = True
            for entry in mine:
                self.stored[address].remove(entry)
            mine.clear()

        cal.add_event.side_effect = add_event
        cal.object_by_uid.side_effect = object_by_uid
        cal.set_properties.side_effect = self.proppatch_error
        cal.delete.side_effect = delete
        return cal

    def second_calendar(self, cal_id, principal=None):
        assert cal_id.startswith("csc_")
        if self.refuse_calendar:
            raise DAVError("403 Forbidden")
        self.calendars.append(self.calendar(principal.address))
        return self.calendars[-1]

    @contextmanager
    def record_responses(self, methods):
        """As the checker's, which sees the requests of the first user only"""
        assert methods == ("POST",)
        self.responses = []
        yield self.responses

    def sleep(self, seconds):
        self.now += seconds


def _run(server, features=None):
    """The features recorded"""
    checker = Mock()
    checker._features_checked = FeatureSet(
        features
        or {
            "scheduling": {"support": "full"},
            "scheduling.mailbox": {"support": "full"},
            "create-calendar": {"support": "full"},
        }
    )
    checker.features_checked = checker._features_checked
    checker.debug_mode = None
    checker.fixture_base_year = 2027
    checker.principal, *checker.extra_principals = server.principals
    checker.calendar = server.main_calendar = server.calendar(server.principals[0].address)
    checker.record_responses = server.record_responses
    check = CheckFreeBusyQueryRFC6638(checker)
    check.second_calendar = server.second_calendar
    with patch.object(checks_mod, "time", Mock(sleep=server.sleep)), suppress(ConnectionError):
        check._run_check()
    return checker._features_checked


def _verdicts(server):
    found = _run(server)
    assert not any(server.stored.values()), "a probe event is left"
    assert all(cal.deleted for cal in server.calendars)
    assert not server.main_calendar.deleted
    return tuple(found._server_features.get(name) for name in (OWN, OTHER))


FULL = {"support": "full"}


## --- the table of servers: what each answers, and the verdicts ---


@pytest.mark.parametrize(
    ("own", "other", "own_verdict", "other_verdict"),
    [
        pytest.param(busy, busy, FULL, FULL, id="Nextcloud, Cyrus, DAViCal with the privilege"),
        pytest.param(
            busy,
            status("3.7;No calendar-home-set property found"),
            FULL,
            {"support": "ungraceful", "behaviour": "request-status 3.7;No calendar-home-set property found"},
            id="Baikal, Davis",
        ),
        pytest.param(
            busy,
            status("3.8;No authority"),
            FULL,
            {"support": "ungraceful", "behaviour": "request-status 3.8;No authority: a permission is missing"},
            id="Stalwart 1.1, DAViCal without the privilege",
        ),
        pytest.param(
            busy,
            empty,
            FULL,
            {"support": "broken", "behaviour": "request-status 2.0 without busy time, although the user is busy"},
            id="SOGo, Stalwart 0.16",
        ),
        pytest.param(
            no_recipient,
            no_recipient,
            {"support": "broken", "behaviour": "the answer has neither busy time nor an error for the user asked for"},
            {"support": "broken", "behaviour": "the answer has neither busy time nor an error for the user asked for"},
            id="Zimbra 8.8",
        ),
    ],
)
def test_servers_with_two_users(own, other, own_verdict, other_verdict):
    assert _verdicts(Server(own, other)) == (own_verdict, other_verdict)


@pytest.mark.parametrize(
    ("own", "lag", "verdict"),
    [
        pytest.param(busy, 0, FULL, id="Zimbra 10.1"),
        pytest.param(busy, 15, FULL, id="Bedework 3"),
        pytest.param(
            http(500),
            0,
            {"support": "ungraceful", "behaviour": "500 OK"},  ## the reason of DAVResponse.from_bytes()
            id="Bedework 5",
        ),
        pytest.param(
            status("3.7;Could not find principal"),
            0,
            {"support": "ungraceful", "behaviour": "request-status 3.7;Could not find principal"},
            id="Infomaniak",
        ),
    ],
)
def test_servers_with_one_user(own, lag, verdict):
    found_own, found_other = _verdicts(Server(own, lag=lag, users=1))
    assert found_own == verdict
    assert found_other["support"] == "unknown"
    assert "only one user configured" in found_other["behaviour"]


def test_a_response_description_beside_the_busy_time():
    """Ox and CCS send DAV:responsedescription, which RFC 6638 section 10.2
    allows.  A caldav that refuses it makes the verdict ungraceful; one that
    reads the answer finds the busy time."""

    def described(address, periods):
        return busy(address, periods).replace(
            "</C:response>", "<D:responsedescription>OK</D:responsedescription></C:response>"
        )

    own, _ = _verdicts(Server(described, users=1))
    if own != FULL:
        assert own["support"] == "ungraceful"
        assert "responsedescription" in own["behaviour"]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("3.8;No authority", id="Xandikos"),
        pytest.param("3.7;Could not find principal", id="Nextcloud, for a user without an e-mail address"),
    ],
)
def test_a_user_without_an_address(text):
    """The principal URL stands in for it; a 3.8 for it is no missing permission"""
    addresses = ("/principals/user1/", "/principals/user2/")
    verdict = {"support": "ungraceful", "behaviour": f"request-status {text}; the user has no mailto: address"}
    assert _verdicts(Server(status(text), status(text), addresses=addresses)) == (verdict, verdict)


@pytest.mark.parametrize("code", [429, 502, 503])
def test_an_overloaded_server_is_no_answer(code):
    """The check ends, and what it has not recorded becomes unknown"""
    with pytest.raises(DAVError):
        _run(Server(own=http(code)))


## --- where the event goes, and what is asked ---


def test_the_event_is_stored_with_the_user_asked_for():
    server = Server()
    _verdicts(server)
    assert [cal.owner for cal in server.calendars] == [USER1, USER2]
    assert len(server.written[USER1]) == len(server.written[USER2]) == 1


def test_an_error_answer_needs_no_event():
    server = Server(own=no_recipient, other=status("3.8;No authority"))
    _verdicts(server)
    assert server.written == {USER1: [], USER2: []}


def test_the_event_goes_where_the_user_is_free():
    """Otherwise its busy time could not be told from that of the others"""
    server = Server(already=["20270109T000000Z/20270110T000000Z", "20270110T103000Z/20270110T104500Z"])
    assert _verdicts(server) == (FULL, FULL)
    assert [period for _, period in server.written[USER1]] == ["20270111T100000Z/20270111T110000Z"]


def test_a_user_busy_all_the_time_is_unknown():
    server = Server(already=["20270109T000000Z/20270123T000000Z"])
    for verdict in _verdicts(server):
        assert verdict["support"] == "unknown"
        assert "already busy" in verdict["behaviour"]
    assert not server.written[USER1] and not server.written[USER2]


def test_no_new_calendar_takes_the_test_calendar():
    """The account may not allow new ones; the second user has no test calendar"""
    server = Server(refuse_calendar=True)
    own, other = _verdicts(server)
    assert own == FULL
    assert len(server.written[USER1]) == 1
    ## the user's own calendar, whose properties are not the probe's to change
    assert not server.main_calendar.set_properties.called
    assert other["support"] == "unknown"
    assert "calendar" in other["behaviour"]


def test_an_event_refused_is_unknown():
    for verdict in _verdicts(Server(refuse_event=True)):
        assert verdict["support"] == "unknown"
        assert "an event cannot be stored" in verdict["behaviour"]


def test_an_event_that_is_never_busy_is_unknown():
    """The calendar may not count towards the busy time: CCS counts those in
    the free-busy set of the inbox.  The second user does not see it either"""
    for verdict in _verdicts(Server(counts=False)):
        assert verdict["support"] == "unknown"
        assert "never busy" in verdict["behaviour"]


def test_empty_answer_without_a_control_is_unknown():
    """The second user cannot ask for the own busy time, so it is not known
    whether the event counts"""
    _, other = _verdicts(Server(own=status("3.7;Could not find principal"), other=empty))
    assert other["support"] == "unknown"


def test_lagging_busy_time_of_the_second_user_is_full():
    assert _verdicts(Server(lag=15)) == (FULL, FULL)


def test_the_event_is_removed_when_the_connection_is_lost():
    server = Server()
    lost = ConnectionError("connection reset by peer")
    server.own = lambda address, periods: lost if periods else empty(address, periods)
    assert _verdicts(server) == (None, None)
    assert len(server.written[USER1]) == 1


def test_the_calendar_is_removed_when_the_connection_is_lost_right_after_making_it():
    server = Server(proppatch_error=ConnectionError("connection reset by peer"))
    assert _verdicts(server) == (None, None)
    assert [cal.owner for cal in server.calendars] == [USER1]


def test_a_refused_property_does_not_stop_the_probe():
    assert _verdicts(Server(proppatch_error=DAVError("403 Forbidden"))) == (FULL, FULL)


LOST_ANSWERS = [ConnectionError("connection reset by peer"), DAVError("500 Internal Server Error")]


@pytest.mark.parametrize("error", LOST_ANSWERS, ids=["no answer", "an error"])
def test_an_event_stored_without_an_answer_is_removed_from_the_test_calendar(error):
    """The calendar stays, so deleting that does not take the event along"""
    server = Server(refuse_calendar=True, lost_answer=error)
    _verdicts(server)
    assert len(server.written[USER1]) == 1


@pytest.mark.parametrize("error", LOST_ANSWERS, ids=["no answer", "an error"])
def test_an_event_stored_without_an_answer_is_removed_from_a_calendar_that_stays(error):
    """Of the second user too, reached where the own query needs no event"""
    server = Server(own=no_recipient, lost_answer=error, keeps_calendars=True)
    _run(server)
    assert len(server.written[USER2]) == 1
    assert not any(server.stored.values())


def test_the_event_is_removed_when_a_later_answer_is_an_error():
    server = Server()
    server.other = lambda address, periods: (status("3.8;No authority") if periods else empty)(address, periods)
    assert _verdicts(server)[1]["support"] == "ungraceful"
    assert len(server.written[USER2]) == 1


## --- the request-status ---


@pytest.mark.parametrize("text", ["2.3;Success; invalid property parameter ignored", " 2.0;Success", "\n  2.0;Success"])
def test_busy_time_delivered_is_full_whatever_the_success_status(text):
    """caldav lists anything not starting with 2.0 among the errors"""
    delivered = status(text, data=True)
    assert _verdicts(Server(delivered, delivered)) == (FULL, FULL)


def test_another_success_status_is_named_where_busy_time_is_missing():
    _, other = _verdicts(Server(other=lambda address, periods: _schedule_response(address, "2.3;Success", [])))
    assert other == {
        "support": "broken",
        "behaviour": "request-status 2.3;Success without busy time, although the user is busy",
    }


def test_success_without_calendar_data_is_broken():
    """caldav leaves such a recipient out, so it looks as Zimbra's does"""
    assert {verdict["support"] for verdict in _verdicts(Server(status(SUCCESS), status(SUCCESS)))} == {"broken"}


@pytest.mark.parametrize("text", ["5.1;Service unavailable", " 5.1;Service unavailable"])
def test_service_unavailable_is_unknown(text):
    """5.1 is likely a temporary failure (RFC 6638 section 3.2.9)"""
    verdict = {"support": "unknown", "behaviour": "request-status 5.1;Service unavailable"}
    assert _verdicts(Server(status(text), status(text))) == (verdict, verdict)


def test_refused_request_is_ungraceful():
    refused = raises(AuthorizationError("403 Forbidden"))
    assert {verdict["support"] for verdict in _verdicts(Server(refused, refused))} == {"ungraceful"}


def test_unreadable_busy_time_is_broken():
    garbled = _schedule_response(USER1, SUCCESS, []).replace("END:VFREEBUSY\n", "")
    own, _ = _verdicts(Server(own=lambda address, periods: garbled, users=1))
    assert own["support"] == "broken"


## --- the feature tree ---


def test_the_other_verdict_does_not_reach_the_parent():
    features = FeatureSet({OTHER: {"support": "ungraceful"}})
    assert features.is_supported(OWN, str) == "full"


def test_without_a_mailbox_nothing_is_asked():
    server = Server()
    found = _run(server, {"scheduling": {"support": "full"}, "scheduling.mailbox": {"support": "unsupported"}})
    assert not server.asked
    assert OWN not in found._server_features and OTHER not in found._server_features
