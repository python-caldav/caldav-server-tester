"""Unit tests for the Check base class"""

## DISCLAIMER: those tests are AI-generated, gone through a very quick human QA

import logging
import urllib.request
from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import _RENAMED_FEATURES, FeatureSet
from caldav.lib.error import DAVError, NotFoundError

from caldav_server_tester.checks_base import Check, ProbedFeatureSet


class TestCheckSetFeature:
    """Test the Check.set_feature method"""

    def create_mock_checker(self, debug_mode="logging") -> Mock:
        """Helper to create a mock checker object"""
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker.debug_mode = debug_mode
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        return checker

    def create_check_instance(self, debug_mode="logging") -> Check:
        """Helper to create a Check instance with mocked dependencies"""
        checker = self.create_mock_checker(debug_mode=debug_mode)
        check = Check(checker)
        check.expected_features = FeatureSet()
        return check

    def test_set_feature_with_true_converts_to_full_support(self) -> None:
        """set_feature(feature, True) should set support to 'full'"""
        check = self.create_check_instance(debug_mode=None)
        check.set_feature("create-calendar", True)

        result = check.checker._features_checked.is_supported("create-calendar", dict)
        assert result == {"support": "full"}

    def test_set_feature_with_false_converts_to_unsupported(self) -> None:
        """set_feature(feature, False) should set support to 'unsupported'"""
        check = self.create_check_instance(debug_mode=None)
        check.set_feature("create-calendar", False)

        result = check.checker._features_checked.is_supported("create-calendar", dict)
        assert result == {"support": "unsupported"}

    def test_set_feature_with_none_converts_to_unknown(self) -> None:
        """set_feature(feature, None) should set support to 'unknown'"""
        check = self.create_check_instance(debug_mode=None)
        check.set_feature("create-calendar", None)

        result = check.checker._features_checked.is_supported("create-calendar", dict)
        assert result == {"support": "unknown"}

    def test_set_feature_with_string_converts_to_dict(self) -> None:
        """set_feature(feature, 'value') should set support to 'value'"""
        check = self.create_check_instance(debug_mode=None)
        check.set_feature("create-calendar", "fragile")

        result = check.checker._features_checked.is_supported("create-calendar", dict)
        assert result == {"support": "fragile"}

    def test_set_feature_with_dict_passes_through(self) -> None:
        """set_feature(feature, dict) should pass the dict through"""
        check = self.create_check_instance(debug_mode=None)
        feature_dict = {"support": "quirk", "behaviour": "test behaviour"}
        check.set_feature("create-calendar", feature_dict)

        result = check.checker._features_checked.is_supported("create-calendar", dict)
        assert result == feature_dict

    def test_set_feature_with_invalid_type_raises_assertion(self) -> None:
        """set_feature with unsupported type should raise AssertionError"""
        check = self.create_check_instance(debug_mode=None)

        with pytest.raises(AssertionError):
            check.set_feature("create-calendar", 123)

        with pytest.raises(AssertionError):
            check.set_feature("create-calendar", [])

    def test_set_feature_debug_mode_none_skips_validation(self) -> None:
        """With debug_mode=None, validation should be skipped"""
        check = self.create_check_instance(debug_mode=None)
        # Should not raise even if expectations don't match
        check.set_feature("create-calendar", True)
        # If we got here without exception, test passed

    def test_set_feature_with_nested_feature_names(self) -> None:
        """Features with dotted names should work correctly"""
        check = self.create_check_instance(debug_mode=None)
        check.set_feature("create-calendar.auto", True)

        result = check.checker._features_checked.is_supported("create-calendar.auto", dict)
        assert result == {"support": "full"}


class TestCheckFeatureChecked:
    """Test the Check.feature_checked method"""

    def create_check_instance(self) -> Check:
        """Helper to create a Check instance"""
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._client_obj = Mock()
        return Check(checker)

    def test_feature_checked_delegates_to_featureset(self) -> None:
        """feature_checked should delegate to the FeatureSet.is_supported method"""
        check = self.create_check_instance()
        check.checker._features_checked.copy_feature_set({"create-calendar": {"support": "full"}}, collapse=False)

        result = check.feature_checked("create-calendar", bool)
        assert result is True

    def test_feature_checked_returns_bool_by_default(self) -> None:
        """feature_checked without return_type should return bool"""
        check = self.create_check_instance()
        check.checker._features_checked.copy_feature_set({"create-calendar": {"support": "full"}}, collapse=False)

        result = check.feature_checked("create-calendar")
        assert isinstance(result, bool)
        assert result is True

    def test_feature_checked_can_return_dict(self) -> None:
        """feature_checked with return_type=dict should return dict"""
        check = self.create_check_instance()
        check.checker._features_checked.copy_feature_set(
            {"create-calendar": {"support": "full", "behaviour": "test"}}, collapse=False
        )

        result = check.feature_checked("create-calendar", dict)
        assert isinstance(result, dict)
        assert result == {"support": "full", "behaviour": "test"}


class TestCheckRunCheck:
    """Test the Check.run_check method and dependency resolution"""

    def test_run_check_executes_dependencies_first(self) -> None:
        """run_check should execute all dependencies before running main check"""

        # Create a dependency check
        class DependencyCheck(Check):
            executed = False
            features_to_be_checked = set()  # Must define this attribute

            def _run_check(self) -> None:
                DependencyCheck.executed = True

        # Create main check that depends on DependencyCheck
        class MainCheck(Check):
            depends_on = {DependencyCheck}
            features_to_be_checked = set()

            def _run_check(self) -> None:
                # Verify dependency was executed first
                assert DependencyCheck.executed

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()

        main_check = MainCheck(checker)
        main_check.run_check()

        assert DependencyCheck.executed

    def test_run_check_only_once_prevents_duplicate_execution(self) -> None:
        """run_check with only_once=True should not re-execute same check"""

        class TestCheck(Check):
            execution_count = 0
            features_to_be_checked = set()

            def _run_check(self) -> None:
                TestCheck.execution_count += 1

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()

        check1 = TestCheck(checker)
        check1.run_check(only_once=True)
        check1.run_check(only_once=True)

        assert TestCheck.execution_count == 1

    def test_run_check_only_once_false_allows_multiple_executions(self) -> None:
        """run_check with only_once=False should allow re-execution"""

        class TestCheck(Check):
            execution_count = 0
            features_to_be_checked = set()

            def _run_check(self) -> None:
                TestCheck.execution_count += 1

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()

        check1 = TestCheck(checker)
        check1.run_check(only_once=False)
        check2 = TestCheck(checker)
        check2.run_check(only_once=False)

        assert TestCheck.execution_count == 2

    def test_run_check_tracks_executed_checks(self) -> None:
        """run_check should add check class to _checks_run set"""

        class TestCheck(Check):
            features_to_be_checked = set()

            def _run_check(self) -> None:
                pass

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()

        check = TestCheck(checker)
        check.run_check()

        assert TestCheck in checker._checks_run

    def test_run_check_restores_client_features(self) -> None:
        """run_check should restore original client features after execution"""
        original_features = FeatureSet()
        original_features.copy_feature_set({"create-calendar": {"support": "full"}}, collapse=False)

        class TestCheck(Check):
            features_to_be_checked = set()

            def _run_check(self) -> None:
                # Modify features during check
                self.checker._client_obj.features = FeatureSet()

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = original_features

        check = TestCheck(checker)
        check.run_check()

        # Features should be restored to original
        assert checker._client_obj.features == original_features

    def test_run_check_verifies_declared_features_checked(self) -> None:
        """run_check should verify all declared features were checked"""

        class TestCheck(Check):
            features_to_be_checked = {"create-calendar", "delete-calendar"}

            def _run_check(self) -> None:
                # Only check create-calendar, not delete-calendar
                self.set_feature("create-calendar", True)

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        checker.debug_mode = None

        check = TestCheck(checker)

        # Should raise AssertionError for missing feature2
        with pytest.raises(AssertionError):
            check.run_check()

    def test_run_check_unset_subfeature_derives_from_parent(self) -> None:
        """When a declared sub-feature is left unprobed but its parent IS set, the
        assert must not fire and is_supported() derives the sub-feature from the
        parent (code review #4 — derivation handles this, no explicit value needed).
        """

        class TestCheck(Check):
            features_to_be_checked = {"search.time-range.todo.no-dtstart"}

            def _run_check(self) -> None:
                ## parent says VTODO time-range search is unsupported, so the
                ## no-dtstart sub-feature can't be probed and is deliberately left
                ## unset; it must derive to "unsupported" via the caldav library.
                self.set_feature("search.time-range.todo", {"support": "unsupported"})

        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        checker.debug_mode = None

        check = TestCheck(checker)
        check.run_check()  # must NOT raise — parent-collapse covers the sub-feature

        assert checker._features_checked.is_supported("search.time-range.todo.no-dtstart", str) == "unsupported"

    def test_run_check_base_class_raises_not_implemented(self) -> None:
        """Calling run_check on base Check class should raise NotImplementedError"""
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()

        check = Check(checker)

        with pytest.raises(NotImplementedError):
            check.run_check()


class TestPollCalendar:
    """Test the shared calendar polling helper on the Check base class.

    Three near-identical poll loops used to live in checks.py (wait for a
    calendar to materialise, wait for it to disappear, and a hand-rolled copy in
    PrepareCalendar).  They are one helper here; these tests pin both polarities
    and the round-trip count, since every extra probe is a network round-trip
    against a server we already know is slow.
    """

    def _check(self, monkeypatch) -> Check:
        import caldav_server_tester.checks_base as base

        monkeypatch.setattr(base.time, "sleep", lambda _s: None)
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        checker.debug_mode = None
        return Check(checker)

    @staticmethod
    def _calendar(fail_times: int) -> Mock:
        """A calendar whose events() raises NotFoundError the first N calls."""
        state = {"n": 0}

        def events():
            state["n"] += 1
            if state["n"] <= fail_times:
                raise NotFoundError("Node could not be found")
            return []

        cal = Mock()
        cal.events.side_effect = events
        cal.probe_count = state
        return cal

    def test_polls_until_accessible(self, monkeypatch) -> None:
        check = self._check(monkeypatch)
        cal = self._calendar(fail_times=3)
        check.checker.principal.calendar.return_value = cal

        found, waited = check._poll_calendar(cal_id="x")

        assert found is cal
        assert waited == 3

    def test_polls_until_gone(self, monkeypatch) -> None:
        """The delete probe wants the opposite polarity: wait for the 404."""
        check = self._check(monkeypatch)
        state = {"n": 0}

        def events():
            state["n"] += 1
            if state["n"] > 2:
                raise NotFoundError("gone at last")
            return []

        cal = Mock()
        cal.events.side_effect = events
        check.checker.principal.calendar.return_value = cal

        found, waited = check._poll_calendar(cal_id="x", until_accessible=False)

        assert found is None
        assert waited == 2

    def test_timeout_returns_none(self, monkeypatch) -> None:
        check = self._check(monkeypatch)
        cal = self._calendar(fail_times=99)
        check.checker.principal.calendar.return_value = cal

        found, waited = check._poll_calendar(cal_id="x", timeout=4)

        assert found is None
        assert waited == 4

    def test_probes_once_per_second(self, monkeypatch) -> None:
        """One accessibility probe per iteration - no redundant re-probe.

        The old helper called _calendar_is_accessible() once more after the loop
        to build its return value, paying an extra round-trip on every call.
        """
        check = self._check(monkeypatch)
        cal = self._calendar(fail_times=99)
        check.checker.principal.calendar.return_value = cal

        check._poll_calendar(cal_id="x", timeout=3)

        ## 4 probes: the immediate one plus one per second waited
        assert cal.probe_count["n"] == 4

    def test_immediate_success_does_not_sleep(self, monkeypatch) -> None:
        import caldav_server_tester.checks_base as base

        slept = []
        monkeypatch.setattr(base.time, "sleep", slept.append)
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        checker.debug_mode = None
        check = Check(checker)
        cal = self._calendar(fail_times=0)
        checker.principal.calendar.return_value = cal

        found, waited = check._poll_calendar(cal_id="x")

        assert (found, waited) == (cal, 0)
        assert slept == []

    def test_polls_a_supplied_calendar_object_without_refetching(self, monkeypatch) -> None:
        """PrepareCalendar polls the object make_calendar returned.

        Re-fetching by cal_id would break on servers where a created calendar
        does not live at the requested cal_id (create-calendar.stable-url
        unsupported - Zimbra hands back an opaque cal://0/NNN URL).
        """
        check = self._check(monkeypatch)
        cal = self._calendar(fail_times=2)

        found, waited = check._poll_calendar(cal=cal)

        assert (found, waited) == (cal, 2)
        check.checker.principal.calendar.assert_not_called()


class TestObservedDelayWarning:
    """An observed delay is checked against the configured one.

    A synchronous-write delay in a server profile is a number somebody wrote by hand, and
    the only way to find out it is too small is to measure the server.  Once a
    probe records how long the server actually took, set_feature compares it
    with what the profile asks a client to sleep and complains through the same
    debug_mode machinery as any other unmet expectation.
    """

    def _check(self, configured=None, debug_mode="logging", own=None) -> Check:
        """``configured`` is the synchronous-write delay, ``own`` maps a
        feature to a delay declared on that feature itself."""
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker.debug_mode = debug_mode
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        check = Check(checker)
        expected = FeatureSet()
        if configured is not None:
            expected.copy_feature_set(
                {"synchronous-write": {"support": "unsupported", "delay": configured}}, collapse=False
            )
        for feature, delay in (own or {}).items():
            expected.copy_feature_set({feature: {"support": "unsupported", "delay": delay}}, collapse=False)
        check.expected_features = expected
        return check

    @staticmethod
    def _delayed(delay, **extra):
        return {"support": "unsupported", "behaviour": "slow to show", "delay": delay, **extra}

    def test_warns_when_the_observed_delay_eats_the_margin(self, caplog) -> None:
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.create-calendar", self._delayed(9))
        assert "observed delay" in caplog.text
        assert "synchronous-write.create-calendar" in caplog.text
        assert "9" in caplog.text and "10" in caplog.text

    def test_quiet_when_the_configured_delay_has_room(self, caplog) -> None:
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.create-calendar", self._delayed(4))
        assert "observed delay" not in caplog.text

    def test_warns_when_nothing_is_configured(self, caplog) -> None:
        """A delay nobody configured is the case worth hearing about."""
        check = self._check(configured=None)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.create-calendar", self._delayed(3))
        assert "observed delay" in caplog.text
        assert "no delay is configured for synchronous-write.create-calendar" in caplog.text

    def test_a_calendar_delay_is_measured_against_its_own_feature(self, caplog) -> None:
        """Infomaniak: object writes are synchronous, so the profile carries
        no synchronous-write delay - the creation delay is declared on
        synchronous-write.create-calendar, and the library polls for it there."""
        check = self._check(own={"synchronous-write.create-calendar": 15})
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.create-calendar", self._delayed(8))
        assert "observed delay" not in caplog.text

    def test_a_calendar_delay_outgrowing_its_own_feature_warns(self, caplog) -> None:
        check = self._check(own={"synchronous-write.delete-calendar": 8})
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.delete-calendar", self._delayed(7))
        assert "configured delay of 8s" in caplog.text

    def test_a_delay_on_another_calendar_feature_does_not_count(self, caplog) -> None:
        check = self._check(own={"synchronous-write.delete-calendar": 15})
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.create-calendar", self._delayed(8))
        assert "no delay is configured for synchronous-write.create-calendar" in caplog.text

    def test_a_lower_bound_always_warns(self, caplog) -> None:
        """The probe gave up waiting, so the real delay is longer than this."""
        check = self._check(configured=100)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write.create-calendar", self._delayed(10, **{"delay-is-lower-bound": True}))
        assert "observed delay" in caplog.text

    def test_a_zero_delay_says_nothing(self, caplog) -> None:
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write", {"support": "full", "save-load-delay": 0, "delay": 0})
        assert "observed delay" not in caplog.text

    def test_timing_keys_are_not_an_unexpected_observation(self, caplog) -> None:
        """A measured delay never equals the configured one to the second.

        The delay has its own comparison; the verdict comparison must not also
        report every run as unexpected because of it.
        """
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write", {"support": "unsupported", "delay": 3, "save-load-delay": 3})
        assert "unexpected" not in caplog.text

    def test_the_verdict_is_still_compared(self, caplog) -> None:
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("synchronous-write", {"support": "full", "save-load-delay": 0})
        assert "unexpected for synchronous-write" in caplog.text

    def test_silent_when_debug_mode_is_off(self, caplog) -> None:
        check = self._check(configured=None, debug_mode=None)
        with caplog.at_level(logging.ERROR):
            check.set_feature("create-calendar", self._delayed(9))
        assert caplog.text == ""

    def test_a_fragile_delay_is_a_retry_window_not_a_write_delay(self, caplog) -> None:
        """A fragile verdict's delay is how long a request had to be re-sent.

        That says nothing about whether writes are processed asynchronously,
        so there is nothing to compare with the configured write delay.
        """
        check = self._check(configured=None)
        with caplog.at_level(logging.ERROR):
            check.set_feature("delete-calendar", {"support": "fragile", "behaviour": "answers 500 for ~1s", "delay": 1})
        assert "observed delay" not in caplog.text

    def test_an_ungraceful_verdict_still_gets_the_delay_checked(self, caplog) -> None:
        """Only a fragile verdict's delay is left out, not every non-positive one."""
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("delete-calendar", {"support": "ungraceful", "behaviour": "slow", "delay": 9})
        assert "observed delay" in caplog.text

    def test_an_unknown_verdict_still_gets_the_delay_checked(self, caplog) -> None:
        """The fragile/unknown early return must not swallow the comparison."""
        check = self._check(configured=10)
        with caplog.at_level(logging.ERROR):
            check.set_feature("delete-calendar", {"support": "unknown", "behaviour": "slow", "delay": 9})
        assert "observed delay" in caplog.text


class TestCheckFeatureUnknownToCaldav:
    """A probe written against an unreleased caldav must not stop the report."""

    UNKNOWN = "no-such-feature-in-this-caldav"

    def create_checker(self, debug_mode=None) -> Mock:
        checker = Mock()
        checker._features_checked = ProbedFeatureSet()
        checker._checks_run = set()
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        checker.debug_mode = debug_mode
        return checker

    def test_check_with_only_unknown_keys_is_skipped(self, caplog) -> None:
        unknown = self.UNKNOWN
        ran = []

        class TestCheck(Check):
            features_to_be_checked = {unknown}

            def _run_check(self) -> None:
                ran.append(True)

        checker = self.create_checker()
        with caplog.at_level(logging.WARNING):
            TestCheck(checker).run_check()

        assert not ran
        assert unknown in caplog.text
        assert TestCheck in checker._checks_run

    @pytest.mark.parametrize("debug_mode", [None, "logging", "assert"])
    def test_known_keys_of_a_partly_unknown_check_are_recorded(self, debug_mode, caplog) -> None:
        unknown = self.UNKNOWN

        class TestCheck(Check):
            features_to_be_checked = {"create-calendar", unknown}

            def _run_check(self) -> None:
                self.set_feature("create-calendar", True)
                self.set_feature(unknown, True)

        checker = self.create_checker(debug_mode)
        with caplog.at_level(logging.WARNING):
            TestCheck(checker).run_check()

        assert checker._features_checked.is_supported("create-calendar", str) == "full"
        assert unknown not in checker._features_checked.dotted_feature_set_list()
        assert unknown in caplog.text
        assert TestCheck in checker._checks_run

    def test_reading_the_unknown_key_costs_only_that_key(self) -> None:
        unknown = self.UNKNOWN

        class TestCheck(Check):
            features_to_be_checked = {"create-calendar", unknown}

            def _run_check(self) -> None:
                assert self.feature_undeterminated(unknown)
                self.record_worse(unknown, {"support": "unsupported"})
                self.set_feature("create-calendar", True)

        checker = self.create_checker()
        TestCheck(checker).run_check()

        assert checker._features_checked.is_supported("create-calendar", str) == "full"
        assert unknown not in checker._features_checked.dotted_feature_set_list()

    def test_a_dependent_check_can_read_the_verdict_of_a_skipped_one(self) -> None:
        unknown = self.UNKNOWN

        class Skipped(Check):
            features_to_be_checked = {unknown}

            def _run_check(self) -> None:
                raise NotImplementedError("must not run")

        class Dependent(Check):
            depends_on = {Skipped}
            features_to_be_checked = {"create-calendar"}

            def _run_check(self) -> None:
                self.set_feature("create-calendar", not self.feature_ungood(unknown))
                assert self.checker.features_checked.is_supported(unknown, dict) == {"support": "unknown"}
                assert self.checker.features_checked.is_supported(unknown, return_defaults=False) is None

        checker = self.create_checker()
        checker.features_checked = checker._features_checked
        Dependent(checker).run_check()

        assert checker._features_checked.is_supported("create-calendar", str) == "unsupported"

    def test_reading_a_renamed_key_still_translates_it(self) -> None:
        old, new = next(iter(_RENAMED_FEATURES.items()))
        features = ProbedFeatureSet()
        features.set_feature(new, "unsupported")
        with pytest.warns(DeprecationWarning):
            assert features.is_supported(old, str) == "unsupported"

    @pytest.mark.parametrize("known_only", [True, False])
    def test_a_failed_assert_always_raises(self, known_only) -> None:
        class TestCheck(Check):
            features_to_be_checked = {"create-calendar"} if known_only else {"create-calendar", self.UNKNOWN}

            def _run_check(self) -> None:
                raise AssertionError("a bug in the probe")

        with pytest.raises(AssertionError, match="a bug in the probe"):
            TestCheck(self.create_checker()).run_check()

    @pytest.mark.filterwarnings("ignore:Unknown feature:UserWarning:caldav")
    def test_setting_an_undeclared_unknown_key_still_raises(self) -> None:
        """A typo in a set_feature() call is not a caldav that is too old."""

        class TestCheck(Check):
            features_to_be_checked = {"create-calendar"}

            def _run_check(self) -> None:
                self.set_feature("create-calendar", True)
                self.set_feature("create-calender", {"support": "full"})

        with pytest.raises(AssertionError):
            TestCheck(self.create_checker("assert")).run_check()


class TestSecondCalendar:
    """Check.second_calendar: an empty calendar at a fixed cal_id, for a probe that needs two.

    Made afresh where calendars can be deleted.  Where they cannot (Synology),
    each one made would stay for good, so the one an earlier run left at that
    cal_id is emptied and used again.
    """

    def _check(self, delete_calendar: str) -> tuple[Check, Mock]:
        checker = Mock()
        checker._features_checked = FeatureSet()
        checker.features_checked = checker._features_checked
        checker.debug_mode = None
        checker._client_obj = Mock()
        checker._client_obj.features = FeatureSet()
        checker.features_checked.set_feature("delete-calendar", {"support": delete_calendar})
        principal = checker._client_obj.principal.return_value
        principal.calendars.return_value = []
        return Check(checker), principal

    @staticmethod
    def _left(name: str, objects: list[Mock], keeps: int = 0) -> Mock:
        """A calendar left by an earlier run; the last ``keeps`` objects survive a delete."""
        held = list(objects)
        doomed = objects[: len(objects) - keeps]
        for obj in doomed:
            obj.delete.side_effect = lambda obj=obj: held.remove(obj)
        cal = Mock()
        cal.name = name
        cal.events.return_value = []
        cal.get_objects.side_effect = lambda: list(held)
        return cal

    def test_undeletable_reuses_and_empties_the_old_one(self) -> None:
        check, principal = self._check("unsupported")
        objects = [Mock(), Mock()]
        old = self._left("csc_probe_cal2", objects)
        principal.calendar.return_value = old

        assert check.second_calendar("csc_probe_cal2") is old

        principal.calendar.assert_called_with(cal_id="csc_probe_cal2")
        principal.make_calendar.assert_not_called()
        for obj in objects:
            obj.delete.assert_called_once()

    def test_undeletable_does_not_reuse_one_it_could_not_empty(self) -> None:
        check, principal = self._check("unsupported")
        principal.calendar.return_value = self._left("csc_probe_cal2", [Mock(), Mock()], keeps=1)

        made = check.second_calendar("csc_probe_cal2")

        assert made is principal.make_calendar.return_value

    def test_undeletable_does_not_reuse_one_it_could_not_list(self) -> None:
        """Any error listing the leftover, not only a DAVError, means make a new one."""
        check, principal = self._check("unsupported")
        old = self._left("csc_probe_cal2", [])
        old.get_objects.side_effect = RuntimeError("sync REPORT went wrong")
        principal.calendar.return_value = old

        made = check.second_calendar("csc_probe_cal2")

        assert made is principal.make_calendar.return_value

    def test_undeletable_makes_one_at_the_fixed_cal_id_when_none_is_left(self) -> None:
        check, principal = self._check("unsupported")
        principal.calendar.return_value.events.side_effect = NotFoundError("gone")

        made = check.second_calendar("csc_probe_cal2")

        assert made is principal.make_calendar.return_value
        principal.make_calendar.assert_called_once_with(cal_id="csc_probe_cal2", name="csc_probe_cal2")

    def test_deletable_deletes_old_ones_by_name_and_makes_a_new(self) -> None:
        check, principal = self._check("full")
        old = self._left("csc_probe_cal2", [])
        principal.calendars.return_value = [self._left("other", []), old]

        made = check.second_calendar("csc_probe_cal2")

        old.delete.assert_called_once()
        assert made is principal.make_calendar.return_value
        principal.make_calendar.assert_called_once_with(cal_id="csc_probe_cal2", name="csc_probe_cal2")

    def test_a_taken_cal_id_falls_back_to_one_made_by_name(self) -> None:
        """A delete the server carries out late leaves the cal_id taken for a while."""
        check, principal = self._check("full")
        fresh = Mock()
        principal.make_calendar.side_effect = [DAVError("405 Method Not Allowed"), fresh]

        assert check.second_calendar("csc_probe_cal2") is fresh
        principal.make_calendar.assert_called_with(name="csc_probe_cal2")


class TestRawRequest:
    """``Check._raw_request`` - the escape hatch for a request the library would
    not make - carries the connection settings the user configured, so a probe
    using it fails for the server's reasons and not for a missing proxy or CA."""

    URL = "https://dav.example.com/.well-known/caldav"

    @staticmethod
    def _session_class():
        """A session class recording on itself: the helper sends from a
        throwaway ``type(client.session)()`` the test holds no reference to."""

        class _Session:
            shared = Mock()
            seen_trust_env = []
            instances = []

            def __init__(self) -> None:
                self.trust_env = True
                self.closed = False
                type(self).instances.append(self)

            def request(self, *args, **kwargs):
                type(self).seen_trust_env.append(self.trust_env)
                return type(self).shared(*args, **kwargs)

            def close(self) -> None:
                self.closed = True

        return _Session

    def _check(self, **overrides) -> Check:
        client = Mock()
        client.session = self._session_class()()
        client.proxy = None
        client.timeout = 42
        client.ssl_verify_cert = "/etc/ssl/test-ca.pem"
        client.ssl_cert = ("client.pem", "client.key")
        client.headers = {"User-Agent": "python-caldav/3.7.0", "Authorization": "Basic c2VjcmV0"}
        for key, value in overrides.items():
            setattr(client, key, value)
        checker = Mock()
        checker._client_obj = client
        return Check(checker)

    def _sent(self, check, *args, **kwargs):
        check._raw_request("GET", self.URL, *args, **kwargs)
        recorder = kwargs["session"].request if "session" in kwargs else type(check.client.session).shared
        ((method, url), sent), *_ = [(c.args, c.kwargs) for c in recorder.call_args_list]
        assert (method, url) == ("GET", self.URL)
        return sent

    def test_tls_settings_and_timeout_are_applied(self) -> None:
        sent = self._sent(self._check())
        assert sent["verify"] == "/etc/ssl/test-ca.pem"
        assert sent["cert"] == ("client.pem", "client.key")
        assert sent["timeout"] == 42

    def test_no_timeout_configured_still_times_out(self) -> None:
        """A probe that hangs forever ends the run, not just the probe."""
        assert self._sent(self._check(timeout=None))["timeout"] == 10

    def test_a_proxy_covers_both_schemes(self) -> None:
        """A redirect from http to https, followed by the OPTIONS probe, must
        not go around the proxy."""
        sent = self._sent(self._check(proxy="http://proxy.example.com:8080"))
        assert sent["proxies"] == {"http": "http://proxy.example.com:8080", "https": "http://proxy.example.com:8080"}

    def test_no_proxy_means_no_proxy_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(urllib.request, "getproxies", dict)
        assert self._sent(self._check())["proxies"] is None

    def test_environment_proxies_survive_the_throwaway_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The client's own session reads HTTPS_PROXY and friends; the probe's,
        with trust_env off, would not."""
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://envproxy.example.com:3128"})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
        assert self._sent(self._check())["proxies"] == {"https": "http://envproxy.example.com:3128"}

    def test_no_proxy_in_the_environment_is_honoured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://envproxy.example.com:3128"})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: host == "dav.example.com")
        assert self._sent(self._check())["proxies"] is None

    def test_a_throwaway_session_without_trust_env_is_used(self) -> None:
        """The client's session carries the login's cookies, and with trust_env
        on the HTTP library substitutes ~/.netrc credentials for a missing auth."""
        check = self._check()
        self._sent(check)
        session_class = type(check.client.session)
        (probe_session,) = [s for s in session_class.instances if s is not check.client.session]
        assert session_class.seen_trust_env == [False]
        assert probe_session.closed

    def test_a_client_without_a_proxy_attribute_is_handled(self) -> None:
        check = self._check()
        del check.client.proxy
        assert self._sent(check)["proxies"] is None

    def test_the_clients_headers_go_along_without_credentials(self) -> None:
        sent = self._sent(self._check(), headers={"Depth": "0"})
        assert sent["headers"] == {"User-Agent": "python-caldav/3.7.0", "Depth": "0"}
        assert sent["auth"] is None

    def test_the_clients_content_negotiation_headers_stay_behind(self) -> None:
        """The client's Accept and Content-Type describe its DAV bodies, not a
        probe: robur answers a well-known GET carrying caldav's
        ``Accept: text/xml, text/calendar`` with 406."""
        headers = {
            "User-Agent": "python-caldav/3.7.0",
            "accept": "text/xml, text/calendar",
            "Content-Type": "text/xml",
        }
        sent = self._sent(self._check(headers=headers))
        assert sent["headers"] == {"User-Agent": "python-caldav/3.7.0"}

    def test_the_caller_may_still_set_content_type(self) -> None:
        sent = self._sent(self._check(), headers={"Content-Type": "application/xml"})
        assert sent["headers"]["Content-Type"] == "application/xml"

    def test_the_caller_overrides_a_setting(self) -> None:
        sent = self._sent(self._check(), timeout=3, allow_redirects=False)
        assert sent["timeout"] == 3
        assert sent["allow_redirects"] is False

    def test_another_session_can_be_used(self) -> None:
        check = self._check()
        session = Mock()
        self._sent(check, session=session)
        type(check.client.session).shared.assert_not_called()
