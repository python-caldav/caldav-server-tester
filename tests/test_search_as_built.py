"""The search probes measure the server, not the library.

caldav's search() rewrites a query where the server's profile says it
needs help: it adds a 1970-2126 time range for a server with a sliding
window, takes the text filters out and filters client-side where
search.combined-is-logical-and is not known to work, splits per
component type.  Some of that happens even with post_filter=False.
During a run the profile is what the probes found so far, so a probe
going through search() with the workarounds on measured caldav plus the
server (OX was graded search.text: full on REPORTs that carried no
text-match).  Every probe search therefore passes
compatibility_workarounds=False.

The text probes below search.text stop where search.text itself was
found not to work: what they would see then is the ignored or failing
text-match, not the sub-feature.
"""

## DISCLAIMER: those tests are AI-generated

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet
from caldav.search import CalDAVSearcher

from caldav_server_tester.checker import ServerQuirkChecker
from caldav_server_tester.checks import (
    CheckAlarmSearch,
    CheckCaseSensitiveSearch,
    CheckGetCurrentUserPrincipal,
    CheckIsNotDefined,
    CheckMakeDeleteCalendar,
    CheckNegatedTextSearch,
    CheckOpenTimeRangeSearch,
    CheckRecurrenceSearch,
    CheckSearch,
    CheckSubstringSearch,
    CheckTextSearch,
    CheckTodoTimeRangeStrict,
    PrepareCalendar,
)


def _checker(*ran) -> ServerQuirkChecker:
    client = Mock()
    client.features = FeatureSet()
    checker = ServerQuirkChecker(client, debug_mode=None)
    checker.calendar = Mock()
    checker.tasklist = Mock()
    checker.journallist = None
    checker.fixture_base_year = 2027
    checker.calendar._request_report_build_resultlist.return_value = (None, [])
    for check in (CheckGetCurrentUserPrincipal, CheckMakeDeleteCalendar, PrepareCalendar, *ran):
        checker._checks_run.add(check)
    return checker


def _calls(checker: ServerQuirkChecker) -> list:
    return [
        call.kwargs for collection in (checker.calendar, checker.tasklist) for call in collection.search.call_args_list
    ]


@pytest.mark.parametrize(
    "check",
    [CheckSearch, CheckIsNotDefined, CheckAlarmSearch, CheckOpenTimeRangeSearch, CheckTodoTimeRangeStrict],
)
def test_calendar_searches_go_out_as_built(check) -> None:
    checker = _checker(*({CheckSearch} - {check}))
    checker.calendar.search.return_value = [Mock()]
    checker.tasklist.search.return_value = [Mock()]
    check(checker).run_check()
    calls = _calls(checker)
    assert calls
    for kwargs in calls:
        assert kwargs.get("post_filter") is False, kwargs
        assert kwargs.get("compatibility_workarounds") is False, kwargs


def test_recurrence_searches_go_out_as_built() -> None:
    """All but the pending-todo search: what include_completed=False sends
    is caldav's own construction (three queries, or a client-side filter),
    and without the workarounds there is nothing to send for it."""
    checker = _checker(CheckSearch)
    checker.calendar.search.return_value = [Mock()]
    checker.tasklist.search.return_value = [Mock()]
    CheckRecurrenceSearch(checker).run_check()
    calls = _calls(checker)
    assert calls
    for kwargs in calls:
        assert kwargs.get("post_filter") is False, kwargs
        pending = kwargs.get("todo") and not kwargs.get("include_completed")
        assert kwargs.get("compatibility_workarounds") is (None if pending else False), kwargs


def test_substring_searches_go_out_as_built(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def search(self, calendar, *args, **kwargs):
        sent.append(kwargs)
        return [Mock()]

    checker = _checker(CheckSearch, CheckTextSearch)
    monkeypatch.setattr(CalDAVSearcher, "_csc_undelayed_search", search)
    CheckSubstringSearch(checker).run_check()
    assert len(sent) == 2
    for kwargs in sent:
        assert kwargs.get("post_filter") is False
        assert kwargs.get("compatibility_workarounds") is False
    assert checker.features_checked.is_supported("search.text.substring", str) == "full"


@pytest.mark.parametrize("level", ["unsupported", "broken", "ungraceful"])
@pytest.mark.parametrize(
    "check",
    [CheckCaseSensitiveSearch, CheckSubstringSearch, CheckNegatedTextSearch],
)
def test_text_probes_stop_where_text_search_does_not_work(monkeypatch: pytest.MonkeyPatch, check, level) -> None:
    def search(self, calendar, *args, **kwargs):
        raise AssertionError("searched although search.text does not work")

    checker = _checker(CheckSearch, CheckTextSearch)
    monkeypatch.setattr(CalDAVSearcher, "_csc_undelayed_search", search)
    checker.calendar._request_report_build_resultlist.side_effect = AssertionError("searched")
    checker.calendar.add_event.side_effect = AssertionError("stored a probe event")
    CheckTextSearch(checker).set_feature("search.text", level)
    check(checker).run_check()
    for feature in check.features_to_be_checked:
        value = checker.features_checked.is_supported(feature, dict)
        assert value["support"] == "unknown", feature
        assert f"search.text is {level}" in value["behaviour"], feature


@pytest.mark.parametrize(
    "check",
    [CheckCaseSensitiveSearch, CheckSubstringSearch, CheckNegatedTextSearch],
)
def test_text_probes_depend_on_the_text_search_probe(check) -> None:
    assert CheckTextSearch in check.depends_on


def test_every_probe_search_without_post_filter_goes_out_as_built() -> None:
    """Read off the source: every .search() call with post_filter=False
    passes compatibility_workarounds=False, also where a mocked run does
    not get to it.  The pending-todo search is the one exception."""
    import ast
    import inspect

    from caldav_server_tester import checks

    allowed = {"todos2"}
    missing = []
    tree = ast.parse(inspect.getsource(checks))
    allowed_calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in allowed:
                allowed_calls.add(id(node.value))
    calls = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "search"):
            continue
        kwargs = {k.arg: k.value for k in node.keywords}
        pf = kwargs.get("post_filter")
        if not (isinstance(pf, ast.Constant) and pf.value is False):
            continue
        calls += 1
        cw = kwargs.get("compatibility_workarounds")
        if id(node) in allowed_calls:
            assert cw is None, f"line {node.lineno}: the pending-todo search needs the workarounds"
        elif not (isinstance(cw, ast.Constant) and cw.value is False):
            missing.append(node.lineno)
    assert calls > 40, "the scan no longer finds the probe searches"
    assert not missing, f"searches with the workarounds on, at lines {missing}"


def _recurrence(features) -> ServerQuirkChecker:
    checker = _checker(CheckSearch)
    for feature, value in features.items():
        CheckSearch(checker).set_feature(feature, value)
    checker.calendar.search.return_value = [Mock()]
    checker.tasklist.search.return_value = [Mock()]
    CheckRecurrenceSearch(checker).run_check()
    return checker


@pytest.mark.parametrize(
    "features",
    [
        {"search.text": "unsupported", "search.combined-is-logical-and": True},
        {"search.text": True, "search.combined-is-logical-and": "unknown"},
        {"search.text": True, "search.combined-is-logical-and": False},
    ],
    ids=["no-text", "combined-unknown", "combined-unsupported"],
)
def test_pending_todo_unknown_where_caldav_sends_no_pending_filter(features) -> None:
    checker = _recurrence({"search.time-range.todo": True, **features})
    value = checker.features_checked.is_supported("search.recurrences.includes-implicit.todo.pending", dict)
    assert value["support"] == "unknown"
    assert "no pending filter" in value["behaviour"]
    assert all(kwargs.get("include_completed") for kwargs in _calls(checker) if kwargs.get("todo"))


def test_pending_todo_probed_where_caldav_sends_the_filter() -> None:
    checker = _recurrence({"search.time-range.todo": True, "search.text": True, "search.combined-is-logical-and": True})
    assert checker.features_checked.is_supported("search.recurrences.includes-implicit.todo.pending", str) == "full"


def _event(uid: str) -> Mock:
    event = Mock()
    event.icalendar_component = {"UID": uid}
    event.component = {"uid": uid}
    return event


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "not-listed"])
def test_is_not_defined_on_an_empty_answer(listed: bool) -> None:
    """Without the 1970-2126 range a search window may hide the fixtures:
    an empty answer is unsupported only where a listing has them"""
    checker = _checker(CheckSearch)
    fixtures = ["csc_event_with_categories", "csc_event_with_class", "csc_event_with_duration", "csc_simple_event1"]

    def search(**kwargs):
        if any(k.startswith("no_") for k in kwargs):
            return []
        return [_event(uid) for uid in fixtures] if listed else []

    checker.calendar.search.side_effect = search
    CheckIsNotDefined(checker).run_check()
    for feature in (
        "search.is-not-defined",
        "search.is-not-defined.category",
        "search.is-not-defined.class",
        "search.is-not-defined.dtend",
    ):
        assert checker.features_checked.is_supported(feature, str) == ("unsupported" if listed else "unknown"), feature


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "not-listed"])
def test_category_on_an_empty_answer(listed: bool) -> None:
    checker = _checker()
    checker.calendar.search.side_effect = lambda **kwargs: (
        [] if "category" in kwargs or not listed else [_event("csc_event_with_categories")]
    )
    checker.tasklist.search.return_value = []
    CheckSearch(checker).run_check()
    assert checker.features_checked.is_supported("search.text.category", str) == (
        "unsupported" if listed else "unknown"
    )
