"""Whether every calendar the calendar home lists at Depth: 1 is there.

Bedework 5 lists a tasks/ calendar, display name and component set and all,
that answers 404 when asked with a PROPFIND of its own; Bedework 3.10 lists
no such calendar.  See https://github.com/python-caldav/caldav/pull/872.
"""

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import AuthorizationError, DAVError
from lxml import etree

from caldav_server_tester.checks import CheckListedMembersExist

FEATURE = "propfind.listed-members-exist"
HOME = "http://dav.example.com/home/"
CALENDAR = "<D:resourcetype><D:collection/><C:calendar/></D:resourcetype>"
COLLECTION = "<D:resourcetype><D:collection/></D:resourcetype>"


def _multistatus(members):
    """``members``: (href, resourcetype xml) pairs"""
    responses = "".join(
        f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>{rt}</D:prop>"
        "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
        for href, rt in members
    )
    xml = (
        '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        f"{responses}</D:multistatus>"
    )
    return Mock(status=207, tree=etree.fromstring(xml.encode()), raw=xml)


def _run_at(home, listing, own=None):
    global HOME
    saved, HOME = HOME, home
    try:
        return _run(listing, own)
    finally:
        HOME = saved


def _run(listing, own=None, home_fails=False):
    """``listing``: the home's Depth: 1 members; ``own``: status (or exception) per URL at depth 0"""
    own = own or {}
    asked = []
    client = Mock()

    def request(url, method="GET", body="", headers=None):
        assert method == "PROPFIND"
        url = str(url)
        if headers["Depth"] == "1":
            assert url == HOME
            if isinstance(listing, Exception):
                raise listing
            return listing
        asked.append(url)
        outcome = own.get(url, 207)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == 207:
            return _multistatus([(url, CALENDAR)])
        if outcome == "207-404":
            xml = (
                '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:"><D:response>'
                f"<D:href>{url}</D:href><D:status>HTTP/1.1 404 Not Found</D:status>"
                "</D:response></D:multistatus>"
            )
            return Mock(status=207, tree=etree.fromstring(xml.encode()), raw=xml)
        return Mock(status=outcome, tree=None, raw="")

    client.request.side_effect = request
    checker = Mock()
    checker._features_checked = FeatureSet()
    checker.debug_mode = None
    checker._client_obj = client
    if home_fails:
        type(checker.principal).calendar_home_set = property(lambda self: (_ for _ in ()).throw(OSError("gone")))
    else:
        checker.principal.calendar_home_set.url = HOME
    CheckListedMembersExist(checker)._run_check()
    return checker._features_checked.is_supported(FEATURE, return_type=dict), asked


def test_every_listed_calendar_answers_is_full():
    listing = _multistatus([("/home/", COLLECTION), ("/home/a/", CALENDAR), ("/home/b/", CALENDAR)])
    verdict, asked = _run(listing)
    assert verdict["support"] == "full"
    assert asked == [HOME + "a/", HOME + "b/"]


def test_a_listed_calendar_answering_404_is_broken():
    """Bedework 5"""
    listing = _multistatus([("/home/", COLLECTION), ("/home/calendar/", CALENDAR), ("/home/tasks/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "tasks/": 404})
    assert verdict == {"support": "broken", "behaviour": "lists a tasks/ calendar that answers 404"}


def test_several_ghosts_are_named():
    listing = _multistatus([("/home/x/", CALENDAR), ("/home/y/", CALENDAR), ("/home/z/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "x/": 404, HOME + "z/": 404})
    assert verdict["support"] == "broken"
    assert "x/" in verdict["behaviour"] and "z/" in verdict["behaviour"] and "y/" not in verdict["behaviour"]


def test_non_calendar_members_are_not_asked():
    """The inbox, outbox and plain collections are not what the hint is about"""
    listing = _multistatus([("/home/", COLLECTION), ("/home/inbox/", COLLECTION), ("/home/cal/", CALENDAR)])
    verdict, asked = _run(listing, own={HOME + "inbox/": 404})
    assert verdict["support"] == "full"
    assert asked == [HOME + "cal/"]


def test_absolute_hrefs_are_followed():
    listing = _multistatus([(HOME + "cal/", CALENDAR)])
    verdict, asked = _run(listing)
    assert verdict["support"] == "full"
    assert asked == [HOME + "cal/"]


def test_other_errors_are_not_ghosts():
    """A 500 or a refusal says nothing about whether the calendar is there"""
    listing = _multistatus([("/home/a/", CALENDAR), ("/home/b/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "a/": 500, HOME + "b/": DAVError("refused")})
    assert verdict["support"] == "unknown"


def test_one_answering_and_one_failing_is_unknown():
    """Every listed calendar is the claim: one that could not be asked leaves it open"""
    listing = _multistatus([("/home/a/", CALENDAR), ("/home/b/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "b/": 500})
    assert verdict["support"] == "unknown"
    assert "b/" in verdict["behaviour"] and "a/" not in verdict["behaviour"]


def test_a_refusal_on_one_calendar_is_unknown():
    listing = _multistatus([("/home/a/", CALENDAR), ("/home/b/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "b/": AuthorizationError(url=HOME + "b/", reason="Forbidden")})
    assert verdict["support"] == "unknown"


@pytest.mark.parametrize("outcome", [503, DAVError("gateway", status=502), ConnectionError("reset")])
def test_an_outage_on_one_calendar_is_raised(outcome):
    """No answer is no verdict, also when the other calendars answered"""
    listing = _multistatus([("/home/a/", CALENDAR), ("/home/b/", CALENDAR)])
    with pytest.raises((DAVError, OSError)):
        _run(listing, own={HOME + "b/": outcome})


@pytest.mark.parametrize("outcome", [410, "207-404"])
def test_gone_and_multistatus_404_are_ghosts(outcome):
    listing = _multistatus([("/home/a/", CALENDAR), ("/home/tasks/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "tasks/": outcome})
    assert verdict["support"] == "broken"
    assert "tasks/" in verdict["behaviour"]


def test_relative_hrefs_are_followed():
    listing = _multistatus([("cal/", CALENDAR)])
    verdict, asked = _run(listing)
    assert verdict["support"] == "full"
    assert asked == [HOME + "cal/"]


def test_hrefs_on_another_host_are_followed():
    other = "http://other.example.com/cal/"
    verdict, asked = _run(_multistatus([(other, CALENDAR)]))
    assert verdict["support"] == "full"
    assert asked == [other]


def test_the_home_differently_encoded_is_not_asked():
    home = "http://dav.example.com/home/a@b/"
    listing = _multistatus([("/home/a%40b/", CALENDAR), ("/home/a%40b/cal/", CALENDAR)])
    _, asked = _run_at(home, listing)
    assert asked == ["http://dav.example.com/home/a%40b/cal/"]


def test_ghost_names_are_decoded_and_relative_to_the_home():
    listing = _multistatus([("/home/sub/my%20tasks/", CALENDAR), ("/home/a/", CALENDAR)])
    verdict, _ = _run(listing, own={HOME + "sub/my%20tasks/": 404})
    assert verdict == {"support": "broken", "behaviour": "lists a sub/my tasks/ calendar that answers 404"}


def test_no_calendar_listed_is_unknown():
    verdict, asked = _run(_multistatus([("/home/", COLLECTION)]))
    assert verdict["support"] == "unknown"
    assert asked == []


def test_failed_listing_is_unknown():
    verdict, _ = _run(Mock(status=500, tree=None, raw=""))
    assert verdict["support"] == "unknown"
    verdict, _ = _run(DAVError("refused", status=403))
    assert verdict["support"] == "unknown"


@pytest.mark.parametrize("listing", [DAVError("gateway", status=502), Mock(status=503, tree=None, raw="")])
def test_an_outage_listing_the_home_is_raised(listing):
    """No answer is no verdict: run_check records the feature unknown"""
    with pytest.raises(DAVError):
        _run(listing)


def test_no_calendar_home_is_unknown():
    verdict, _ = _run(_multistatus([]), home_fails=True)
    assert verdict["support"] == "unknown"
