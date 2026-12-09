"""Unit tests for CheckNegatedTextSearch (search.text.negate).

RFC 4791 section 9.7.5: a text-match with negate-condition="yes" matches
where the plain one does not.  A server ignoring the attribute returns the
un-negated result set, the complement of what was asked for.
"""

## DISCLAIMER: those tests are AI-generated

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import PutError, ReportError
from caldav.search import CalDAVSearcher
from lxml import etree

from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import CheckNegatedTextSearch

FEATURE = "search.text.negate"
TARGET = "csc_negate_probe"
TARGET_SUMMARY = "cscnegateprobe"
OTHERS = {
    "csc_event_with_categories": "event with categories",
    "csc_event_with_class": "event with confidential class",
    "csc_monthly_recurring_event": "monthly recurring event",
}
ALL = {TARGET: TARGET_SUMMARY, **OTHERS}


def _event(uid: str, summary: str | None, cls: str | None = None) -> Mock:
    event = Mock()
    component = {"UID": uid}
    if summary is not None:
        component["SUMMARY"] = summary
    if cls is not None:
        component["CLASS"] = cls
    event.icalendar_component = component
    return event


def _events(uids) -> list[Mock]:
    return [_event(uid, ALL.get(uid)) for uid in uids]


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("caldav_server_tester.checks.time.sleep", lambda seconds: None)


class _Lazy:
    """One answer per query of that kind, in turn"""

    def __init__(self, answers) -> None:
        self.answers = answers


def _kind(xml) -> str:
    text = etree.tostring(xml.xmlelement()).decode()
    if "negate-condition" in text:
        return "negated"
    if "text-match" in text:
        return "plain"
    return "all"


def _probe(
    negated=(), plain=(TARGET,), every=tuple(ALL), extra=(), stored=None, features=None, log=None
) -> tuple[CheckNegatedTextSearch, list]:
    """Each answer an iterable of UIDs, or an exception to raise; ``log``
    gets the kind of each query, in order"""
    answers = {"negated": negated, "plain": plain, "all": every}
    sent = []

    def report(xml, comp_class=None, *args, **kwargs):
        kind = _kind(xml)
        sent.append((kind, etree.tostring(xml.xmlelement()).decode()))
        if log is not None:
            log.append(kind)
        answer = answers[kind]
        if isinstance(answer, _Lazy):
            answer = next(answer.answers)
        if isinstance(answer, Exception):
            raise answer
        objects = _events(answer)
        if kind == "all":
            objects += list(extra)
        return (None, objects)

    cal = Mock()
    cal._request_report_build_resultlist.side_effect = report
    if stored is not None:
        cal.add_event.side_effect = stored
    sent.append(("calendar", cal))
    client = Mock()
    client.features = FeatureSet(features or {})
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker.calendar = cal
    check = CheckNegatedTextSearch(checker)
    check._run_check()
    return check, sent


def _value(check: CheckNegatedTextSearch) -> dict:
    return check.checker.features_checked.is_supported(FEATURE, dict)


def _support(check: CheckNegatedTextSearch) -> str:
    return check.checker.features_checked.is_supported(FEATURE, str)


def test_the_feature_is_defined() -> None:
    assert FEATURE in FeatureSet.FEATURES
    assert FeatureSet.FEATURES[FEATURE]["default"] == {"support": "full"}


def test_full_when_the_negation_is_honoured() -> None:
    check, sent = _probe(negated=OTHERS)
    assert _support(check) == "full"
    negated = [body for kind, body in sent if kind == "negated"]
    cal = sent[0][1]
    assert cal.add_event.call_args.kwargs["summary"] == TARGET_SUMMARY
    assert cal.add_event.call_args.kwargs["uid"] == TARGET
    cal.add_event.return_value.delete.assert_called_once()
    assert negated and 'negate-condition="yes"' in negated[0]
    assert "SUMMARY" in negated[0] and TARGET_SUMMARY in negated[0]
    assert "VEVENT" in negated[0]


def test_an_event_without_summary_may_come_back_or_not() -> None:
    nosummary = _event("csc_no_summary", None)
    check, _ = _probe(negated=OTHERS, extra=[nosummary])
    assert _support(check) == "full"


@pytest.mark.parametrize("cls", ["CONFIDENTIAL", "PRIVATE"])
def test_a_non_public_event_may_come_back_or_not(cls: str) -> None:
    ## Zimbra matches no text-match against them, plain or negated
    hidden = _event("csc_event_hidden", "event with a class", cls)
    check, _ = _probe(negated=OTHERS, extra=[hidden])
    assert _support(check) == "full"


def test_a_public_event_must_come_back() -> None:
    public = _event("csc_event_public", "event with a class", "PUBLIC")
    check, _ = _probe(negated=OTHERS, extra=[public])
    assert _support(check) == "broken"


def test_unsupported_when_the_un_negated_set_comes_back() -> None:
    check, _ = _probe(negated=(TARGET,))
    assert _support(check) == "unsupported"
    assert "un-negated" in _value(check)["behaviour"]


def test_broken_when_every_event_comes_back() -> None:
    check, _ = _probe(negated=ALL)
    assert _support(check) == "broken"
    assert "every event" in _value(check)["behaviour"]


def test_broken_when_nothing_comes_back() -> None:
    check, _ = _probe(negated=())
    assert _support(check) == "broken"
    assert "nothing" in _value(check)["behaviour"]


def test_broken_when_some_non_matching_events_are_missing() -> None:
    check, _ = _probe(negated=list(OTHERS)[:1])
    assert _support(check) == "broken"


def test_ungraceful_when_the_negated_query_is_refused() -> None:
    check, _ = _probe(negated=ReportError("400 Bad Request"))
    assert _support(check) == "ungraceful"


def test_a_failure_without_an_answer_records_nothing() -> None:
    ## Not a DAVError: no handler catches it, so it ends the check, and
    ## run_check records what was not probed as unknown
    with pytest.raises(ConnectionError):
        _probe(negated=ConnectionError("connection reset"))


## require_answer: a gateway or an overload is no statement about the
## feature, so it is raised again rather than graded


def test_a_gateway_error_on_the_negated_query_is_raised() -> None:
    with pytest.raises(ReportError):
        _probe(negated=ReportError("502 Bad Gateway"))


def test_an_overload_on_the_plain_query_is_raised() -> None:
    with pytest.raises(ReportError):
        _probe(negated=OTHERS, plain=ReportError("503 Service Unavailable"))


def test_a_gateway_timeout_on_the_store_is_raised() -> None:
    with pytest.raises(PutError):
        _probe(negated=OTHERS, stored=PutError("504 Gateway Timeout"))


@pytest.mark.parametrize(
    "plain",
    [(), tuple(ALL), ("csc_event_with_categories",)],
    ids=["finds-nothing", "ignores-the-filter", "finds-the-wrong-event"],
)
def test_unknown_when_a_plain_text_match_does_not_work(plain) -> None:
    check, sent = _probe(negated=(TARGET,), plain=plain)
    assert _support(check) == "unknown"
    assert "plain text-match" in _value(check)["behaviour"]


def test_unknown_when_the_plain_text_match_is_refused() -> None:
    check, _ = _probe(negated=OTHERS, plain=ReportError("400 Bad Request"))
    assert _support(check) == "unknown"


def test_the_plain_match_is_retried_while_the_server_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Stalwart finds a just-stored object by its text a moment later
    sleeps = []
    monkeypatch.setattr("caldav_server_tester.checks.time.sleep", sleeps.append)
    answers = iter([(), (), (TARGET,)])
    check, sent = _probe(negated=OTHERS, plain=_Lazy(answers))
    assert _support(check) == "full"
    assert sleeps == [1, 2]


def test_the_queries_wait_out_the_search_cache_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    ## Purelymail's index lags by up to minutes; a raw REPORT bypasses the
    ## wrap of CalDAVSearcher.search that waits for it elsewhere.  The wait
    ## comes before the listing too: Bedework 3 lags in plain listings.
    log = []
    monkeypatch.setattr("caldav_server_tester.checks_base.time.sleep", lambda seconds: log.append(seconds))
    try:
        check, _ = _probe(
            negated=OTHERS,
            features={"search-cache": {"behaviour": "delay", "delay": 180, "filtered-only": True}},
            log=log,
        )
    finally:
        CalDAVSearcher._csc_search_delay = 0
    assert _support(check) == "full"
    assert 170 < log[0] <= 180
    assert log[1:] == ["all", "plain", "negated"]


def test_unknown_when_the_plain_match_never_finds_the_event(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = []
    monkeypatch.setattr("caldav_server_tester.checks.time.sleep", sleeps.append)
    check, _ = _probe(negated=OTHERS, plain=())
    assert _support(check) == "unknown"
    assert sleeps == [1, 2, 4]


def test_unknown_when_no_other_event_is_listed() -> None:
    check, _ = _probe(negated=(), every=(TARGET,))
    assert _support(check) == "unknown"


def test_unknown_when_the_probe_event_is_refused() -> None:
    check, sent = _probe(negated=OTHERS, stored=ReportError("403 Forbidden"))
    assert _support(check) == "unknown"
    assert [kind for kind, _ in sent] == ["calendar"]


def test_the_probe_event_is_deleted_when_a_query_fails() -> None:
    cal = Mock()
    cal._request_report_build_resultlist.side_effect = ConnectionError("connection reset")
    client = Mock()
    client.features = FeatureSet()
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker.calendar = cal
    with pytest.raises(ConnectionError):
        CheckNegatedTextSearch(checker)._run_check()
    cal.add_event.return_value.delete.assert_called_once()


def test_the_missing_events_are_named() -> None:
    check, _ = _probe(negated=list(OTHERS)[:1])
    assert "csc_monthly_recurring_event" in _value(check)["behaviour"]
