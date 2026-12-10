"""Unit tests for CheckCaseSensitiveSearch (search.text.case-sensitive and
search.text.case-insensitive).

The probe searches the fixtures for "Simple", "simple" and "SIMPLE"; only
csc_simple_event1 has the word in its SUMMARY.  A server that ignores the
text-match answers with whatever it lists, and the case verdicts then mean
nothing.
"""

## DISCLAIMER: those tests are AI-generated

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import ReportError
from caldav.search import CalDAVSearcher

from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import CheckCaseSensitiveSearch

SENSITIVE = "search.text.case-sensitive"
INSENSITIVE = "search.text.case-insensitive"
EVENTS = {
    "csc_simple_event1": "simple event with a start time and an end time",
    "csc_simple_event2": "event with a start time but no end time",
    "csc_event_with_categories": "event with categories",
}


def _event(uid: str) -> Mock:
    event = Mock()
    event.icalendar_component = {"UID": uid, "SUMMARY": EVENTS[uid]}
    return event


def _honest(text: str | None, case_sensitive: bool, visible) -> list[str]:
    if text is None:
        return list(visible)
    if case_sensitive:
        return [uid for uid in visible if text in EVENTS[uid]]
    return [uid for uid in visible if text.lower() in EVENTS[uid].lower()]


def _probe(monkeypatch: pytest.MonkeyPatch, server=_honest, visible=tuple(EVENTS)) -> ServerQuirkChecker:
    """``server(text, case_sensitive, visible)`` gives the UIDs found; text
    is None for the unfiltered listing"""

    def search(self, calendar, *args, **kwargs):
        assert kwargs.get("post_filter") is False
        assert kwargs.get("compatibility_workarounds") is False
        text = self._property_filters.get("summary")
        case_sensitive = self._property_case_sensitive.get("summary", True)
        return [_event(uid) for uid in server(text, case_sensitive, visible)]

    client = Mock()
    client.features = FeatureSet({})
    ## Built before the patch: the first checker in a process wraps
    ## CalDAVSearcher.search once, and would otherwise wrap this fake
    ## and leave the class without its wrapper for later tests.
    checker = ServerQuirkChecker(client, debug_mode=None)
    monkeypatch.setattr(CalDAVSearcher, "search", search)
    checker.calendar = Mock()
    CheckCaseSensitiveSearch(checker)._run_check()
    return checker


def _support(checker: ServerQuirkChecker, feature: str) -> str:
    return checker.features_checked.is_supported(feature, str)


def _behaviour(checker: ServerQuirkChecker, feature: str) -> str:
    return checker.features_checked.is_supported(feature, dict).get("behaviour", "")


def test_full_on_a_server_that_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    checker = _probe(monkeypatch)
    assert _support(checker, SENSITIVE) == "full"
    assert _support(checker, INSENSITIVE) == "full"


def test_case_sensitive_unsupported_when_octet_ignores_case(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(text, case_sensitive, visible):
        return _honest(text, False, visible)

    checker = _probe(monkeypatch, server)
    assert _support(checker, SENSITIVE) == "unsupported"
    assert _support(checker, INSENSITIVE) == "full"


def test_case_insensitive_unsupported_when_casemap_keeps_case(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(text, case_sensitive, visible):
        return _honest(text, True, visible)

    checker = _probe(monkeypatch, server)
    assert _support(checker, SENSITIVE) == "full"
    assert _support(checker, INSENSITIVE) == "unsupported"


def test_unknown_when_every_event_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Robur: the text-match is ignored, every event comes back
    checker = _probe(monkeypatch, lambda text, case_sensitive, visible: list(visible))
    for feature in (SENSITIVE, INSENSITIVE):
        assert _support(checker, feature) == "unknown"
        assert "ignored" in _behaviour(checker, feature)


def test_unknown_when_one_unmatching_event_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Ox: the text-match is ignored, and the sliding window shows only
    ## one event, which does not have the text
    checker = _probe(
        monkeypatch,
        lambda text, case_sensitive, visible: list(visible),
        visible=("csc_event_with_categories",),
    )
    for feature in (SENSITIVE, INSENSITIVE):
        assert _support(checker, feature) == "unknown"
        assert "ignored" in _behaviour(checker, feature)


def test_unknown_when_the_fixture_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Nothing with the text is visible at all, so finding nothing says
    ## nothing about the collations
    checker = _probe(monkeypatch, visible=())
    for feature in (SENSITIVE, INSENSITIVE):
        assert _support(checker, feature) == "unknown"
        assert "finds nothing" in _behaviour(checker, feature)
        assert "does not have it either" in _behaviour(checker, feature)


def test_unknown_when_only_the_fixture_is_visible_while_ignoring(monkeypatch: pytest.MonkeyPatch) -> None:
    ## No answer holds an event without the word, but the word no event
    ## has is "found" too
    checker = _probe(
        monkeypatch,
        lambda text, case_sensitive, visible: list(visible),
        visible=("csc_simple_event1",),
    )
    for feature in (SENSITIVE, INSENSITIVE):
        assert _support(checker, feature) == "unknown"
        assert "ignored" in _behaviour(checker, feature)
        assert "cscnomatchprobe" in _behaviour(checker, feature)


def _finds_nothing(text, case_sensitive, visible):
    return list(visible) if text is None else []


def _whole_value(text, case_sensitive, visible):
    if text is None:
        return list(visible)
    if case_sensitive:
        return [uid for uid in visible if EVENTS[uid] == text]
    return [uid for uid in visible if EVENTS[uid].lower() == text.lower()]


@pytest.mark.parametrize("server", [_finds_nothing, _whole_value], ids=["finds-nothing", "whole-value"])
def test_unknown_when_simple_finds_nothing(monkeypatch: pytest.MonkeyPatch, server) -> None:
    ## Bedework finds nothing, Zimbra matches whole values only; an
    ## exact-case substring has to match under both collations
    checker = _probe(monkeypatch, server)
    for feature in (SENSITIVE, INSENSITIVE):
        assert _support(checker, feature) == "unknown"
        assert "finds nothing" in _behaviour(checker, feature)
        assert "listing has it" in _behaviour(checker, feature)


def test_a_refused_octet_search_still_probes_casemap(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(text, case_sensitive, visible):
        if text is not None and case_sensitive:
            raise ReportError("412 Precondition Failed: supported-collation")
        return _honest(text, case_sensitive, visible)

    checker = _probe(monkeypatch, server)
    assert _support(checker, SENSITIVE) == "ungraceful"
    assert _support(checker, INSENSITIVE) == "full"


def test_a_refused_octet_search_with_casemap_finding_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(text, case_sensitive, visible):
        if text is not None and case_sensitive:
            raise ReportError("412 Precondition Failed: supported-collation")
        return _finds_nothing(text, case_sensitive, visible)

    checker = _probe(monkeypatch, server)
    assert _support(checker, SENSITIVE) == "ungraceful"
    assert _support(checker, INSENSITIVE) == "unknown"


def test_an_answered_listing_error_is_no_obstacle(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(text, case_sensitive, visible):
        if text is None:
            raise ReportError("403 Forbidden")
        return _honest(text, case_sensitive, visible)

    checker = _probe(monkeypatch, server)
    assert _support(checker, SENSITIVE) == "full"
    assert _support(checker, INSENSITIVE) == "full"


@pytest.mark.parametrize(
    "status", ["502 Bad Gateway", "503 Service Unavailable", "504 Gateway Timeout", "429 Too Many Requests"]
)
@pytest.mark.parametrize("failing", [None, "Simple", "SIMPLE"], ids=["listing", "octet", "casemap"])
def test_an_unanswered_search_is_raised(monkeypatch: pytest.MonkeyPatch, status: str, failing) -> None:
    ## A gateway, an overload or rate limiting is no statement about the
    ## feature: raised, not graded
    def server(text, case_sensitive, visible):
        if text == failing:
            raise ReportError(status)
        return _honest(text, case_sensitive, visible)

    with pytest.raises(ReportError):
        _probe(monkeypatch, server)


def test_casemap_query_ignored_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(text, case_sensitive, visible):
        if not case_sensitive:
            return list(visible)
        return _honest(text, case_sensitive, visible)

    checker = _probe(monkeypatch, server)
    assert _support(checker, SENSITIVE) == "full"
    assert _support(checker, INSENSITIVE) == "unknown"
    assert "ignored" in _behaviour(checker, INSENSITIVE)
