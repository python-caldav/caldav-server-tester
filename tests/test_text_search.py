"""Unit tests for CheckTextSearch (search.text and search.text.uid).

The probe stores one event with a one-word SUMMARY and searches SUMMARY
for that word and for a control word no event has; then UID for the
event's UID and for a control UID.  The searches go out with the
library's workarounds off and no client-side filtering, so what comes
back is what the server answered.  iCloud answers any UID filter with
412 (https://github.com/python-caldav/caldav/issues/783); OX, SOGo and
Robur ignore a text-match on SUMMARY, SOGo filters on UID.
"""

## DISCLAIMER: those tests are AI-generated

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import AuthorizationError, DAVError, PutError, ReportError
from caldav.search import CalDAVSearcher

from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import CheckTextSearch

TEXT = "search.text"
UID = "search.text.uid"
TARGET = "csc_textsearch_probe"
WORD = "csctextsearchprobe"
OTHERS = {
    "csc_simple_event1": "simple event with a start time and an end time",
    "csc_event_with_categories": "event with categories",
}
ALL = {TARGET: WORD, **OTHERS}


def _event(uid: str) -> Mock:
    event = Mock()
    event.icalendar_component = {"UID": uid, "SUMMARY": ALL.get(uid, "")}
    return event


def _honest(prop: str | None, value: str | None, visible) -> list[str]:
    """A server that filters: the UIDs whose property contains the value"""
    if prop is None:
        return list(visible)
    if prop == "uid":
        return [uid for uid in visible if value in uid]
    return [uid for uid in visible if value.lower() in ALL[uid].lower()]


def _ignores_summary(prop, value, visible):
    """SOGo: a text-match on SUMMARY is ignored, UID is filtered"""
    if prop == "summary":
        return list(visible)
    return _honest(prop, value, visible)


def _ignores_all(prop, value, visible):
    """OX and Robur: every text-match is ignored"""
    return list(visible)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("caldav_server_tester.checks.time.sleep", lambda seconds: None)


def _probe(
    monkeypatch: pytest.MonkeyPatch, server=_honest, visible=tuple(ALL), stored=None, features=None, log=None, cal=None
):
    """``server(prop, value, visible)`` gives the UIDs found, or raises;
    prop and value are None for an unfiltered listing.  ``log`` gets
    (prop, value) of each search, in order."""

    def search(self, calendar, *args, **kwargs):
        assert kwargs.get("post_filter") is False
        assert kwargs.get("compatibility_workarounds") is False
        assert self.event
        props = list(self._property_filters)
        assert len(props) <= 1
        prop = props[0] if props else None
        value = self._property_filters[prop] if prop else None
        if log is not None:
            log.append((prop, value))
        return [_event(uid) for uid in server(prop, value, visible)]

    client = Mock()
    client.features = FeatureSet(features or {})
    checker = ServerQuirkChecker(client, debug_mode=None)
    ## The undelayed search: the search-cache wrapper stays in place
    monkeypatch.setattr(CalDAVSearcher, "_csc_undelayed_search", search)
    cal = cal or Mock()
    if stored is not None:
        cal.add_event.side_effect = stored
    checker.calendar = cal
    CheckTextSearch(checker)._run_check()
    return checker, cal


def _support(checker: ServerQuirkChecker, feature: str) -> str:
    return checker.features_checked.is_supported(feature, str)


def _behaviour(checker: ServerQuirkChecker, feature: str) -> str:
    return checker.features_checked.is_supported(feature, dict).get("behaviour", "")


def test_the_check_declares_both_features() -> None:
    assert CheckTextSearch.features_to_be_checked == {TEXT, UID}


def test_full_on_a_server_that_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    log = []
    checker, cal = _probe(monkeypatch, log=log)
    assert _support(checker, TEXT) == "full"
    assert _support(checker, UID) == "full"
    assert cal.add_event.call_args.kwargs["uid"] == TARGET
    assert cal.add_event.call_args.kwargs["summary"] == WORD
    cal.add_event.return_value.delete.assert_called_once()
    searched = {(prop, value) for prop, value in log}
    assert ("summary", WORD) in searched
    assert ("uid", TARGET) in searched
    ## A control word and a control UID no event has
    controls = [value for prop, value in searched if (prop, value) not in {("summary", WORD), ("uid", TARGET)}]
    assert len(controls) == 2
    ## Not even a prefix in common with the probe word and UID
    assert all(value[4:8] not in WORD and value[4:8] not in TARGET for value in controls)


def test_sogo_filters_uid_only(monkeypatch: pytest.MonkeyPatch) -> None:
    checker, _ = _probe(monkeypatch, _ignores_summary)
    assert _support(checker, TEXT) == "unsupported"
    assert "ignored" in _behaviour(checker, TEXT)
    assert _support(checker, UID) == "full"


def test_unsupported_when_every_text_match_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    checker, _ = _probe(monkeypatch, _ignores_all)
    assert _support(checker, TEXT) == "unsupported"
    assert _support(checker, UID) == "unsupported"


def test_unsupported_when_only_the_target_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    ## OX's sliding window may show only the probe event: the control word
    ## finding it gives the ignored filter away
    checker, _ = _probe(monkeypatch, _ignores_all, visible=(TARGET,))
    assert _support(checker, TEXT) == "unsupported"
    assert _support(checker, UID) == "unsupported"


def test_broken_when_the_word_finds_events_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    ## The control finds nothing, so the text-match is looked at, wrongly
    def server(prop, value, visible):
        if prop == "summary" and value == WORD:
            return list(visible)
        return _honest(prop, value, visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "broken"


def test_broken_when_the_control_finds_other_events_and_the_word_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(prop, value, visible):
        if prop == "summary":
            return [] if value == WORD else ["csc_simple_event1"]
        return _honest(prop, value, visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "broken"
    assert "which no event has" in _behaviour(checker, TEXT)


def test_unsupported_when_the_control_finds_what_the_word_finds(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Ignored, and the probe event hidden (a search window): both answer
    ## with the same listing
    def server(prop, value, visible):
        if prop == "summary":
            return ["csc_simple_event1", "csc_event_with_categories"]
        return _honest(prop, value, visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "unsupported"


def test_a_prefix_matching_server_does_not_find_the_probe_with_the_control(monkeypatch: pytest.MonkeyPatch) -> None:
    ## A server matching on a shared prefix of a few characters
    def server(prop, value, visible):
        if prop is None:
            return list(visible)
        field = (lambda uid: uid) if prop == "uid" else ALL.get
        return [uid for uid in visible if field(uid)[:6] == value[:6]]

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "full"
    assert _support(checker, UID) == "full"


def test_broken_when_the_word_finds_nothing_while_the_event_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Bedework finds nothing for a text-match
    def server(prop, value, visible):
        return list(visible) if prop is None else []

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "broken"
    assert "finds nothing" in _behaviour(checker, TEXT)
    assert _support(checker, UID) == "broken"


def test_unknown_when_the_word_finds_nothing_and_the_event_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    checker, _ = _probe(monkeypatch, visible=tuple(OTHERS))
    assert _support(checker, TEXT) == "unknown"
    assert _support(checker, UID) == "unknown"


def test_broken_when_another_event_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(prop, value, visible):
        if prop == "summary" and value == WORD:
            return ["csc_simple_event1"]
        return _honest(prop, value, visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "broken"
    assert _support(checker, UID) == "full"


def test_the_word_is_retried_while_the_server_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Stalwart finds a just-stored object by its text a moment later
    sleeps = []
    monkeypatch.setattr("caldav_server_tester.checks.time.sleep", sleeps.append)
    misses = iter([True, True])

    def server(prop, value, visible):
        if prop == "summary" and value == WORD and next(misses, False):
            return []
        return _honest(prop, value, visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "full"
    assert sleeps == [1, 2]


def test_the_searches_wait_out_the_search_cache_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Purelymail's index lags by up to minutes
    log = []
    monkeypatch.setattr("caldav_server_tester.checks_base.time.sleep", lambda seconds: log.append(seconds))
    try:
        checker, _ = _probe(
            monkeypatch,
            features={"search-cache": {"behaviour": "delay", "delay": 180, "filtered-only": True}},
            log=log,
        )
    finally:
        CalDAVSearcher._csc_search_delay = 0
    assert _support(checker, TEXT) == "full"
    assert 170 < log[0] <= 180
    assert log[1][0] == "summary"


@pytest.mark.parametrize(
    "exc", [ReportError("412"), AuthorizationError("403"), DAVError("500")], ids=["412", "403", "500"]
)
def test_ungraceful_when_the_search_is_refused(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def server(prop, value, visible):
        if prop is not None:
            raise exc
        return list(visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "ungraceful"
    assert _support(checker, UID) == "ungraceful"


def test_icloud_refuses_uid_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(prop, value, visible):
        if prop == "uid":
            raise ReportError("412 Precondition Failed")
        return _honest(prop, value, visible)

    checker, _ = _probe(monkeypatch, server)
    assert _support(checker, TEXT) == "full"
    assert _support(checker, UID) == "ungraceful"


@pytest.mark.parametrize("status", ["502 Bad Gateway", "503 Service Unavailable", "429 Too Many Requests"])
def test_an_unanswered_search_is_raised(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    def server(prop, value, visible):
        if prop == "summary":
            raise ReportError(status)
        return _honest(prop, value, visible)

    with pytest.raises(ReportError):
        _probe(monkeypatch, server)


def test_the_probe_event_is_deleted_when_a_search_is_not_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    def server(prop, value, visible):
        raise ReportError("503 Service Unavailable")

    cal = Mock()
    with pytest.raises(ReportError):
        _probe(monkeypatch, server, cal=cal)
    cal.add_event.return_value.delete.assert_called_once()


def test_unknown_when_the_probe_event_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    log = []
    checker, _ = _probe(monkeypatch, stored=PutError("403 Forbidden"), log=log)
    assert _support(checker, TEXT) == "unknown"
    assert _support(checker, UID) == "unknown"
    assert "could not be stored" in _behaviour(checker, TEXT)
    assert log == []
