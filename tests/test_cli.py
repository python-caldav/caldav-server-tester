"""Tests for the CLI (caldav_server_tester.py click application)"""

import sys
import types
from unittest.mock import MagicMock, Mock, patch

import pytest
from click.testing import CliRunner

from caldav_server_tester import caldav_server_tester as cst
from caldav_server_tester.caldav_server_tester import (
    _find_caldav_test_registry,
    check_server_compatibility,
)


class TestCliConfigSection:
    """Test --config-section CLI option"""

    def test_config_section_option_exists(self) -> None:
        """--config-section should be a valid CLI option"""
        runner = CliRunner()
        result = runner.invoke(check_server_compatibility, ["--help"])
        assert "--config-section" in result.output

    def test_config_section_is_passed_to_get_davclient(self) -> None:
        """--config-section value should be passed through to get_davclient"""
        runner = CliRunner()
        with (
            patch(
                "caldav_server_tester.caldav_server_tester._find_caldav_test_registry",
                return_value=None,
            ),
            patch(
                "caldav_server_tester.caldav_server_tester.get_davclient",
                return_value=None,
            ) as mock_get,
        ):
            runner.invoke(
                check_server_compatibility,
                ["--config-section", "myserver"],
            )
            mock_get.assert_called_once()
            call_kwargs = mock_get.call_args
            assert call_kwargs.kwargs.get("config_section") == "myserver" or (
                len(call_kwargs.args) > 0 and "myserver" in call_kwargs.args
            )


class TestCliListChecks:
    """Test --list-checks CLI option"""

    def test_list_checks_option_exists(self) -> None:
        """--list-checks should be a valid CLI option"""
        runner = CliRunner()
        result = runner.invoke(check_server_compatibility, ["--help"])
        assert "--list-checks" in result.output

    def test_list_checks_prints_class_names_and_exits(self) -> None:
        """--list-checks should print check class names without connecting to a server"""
        runner = CliRunner()
        result = runner.invoke(check_server_compatibility, ["--list-checks"])
        assert result.exit_code == 0
        assert "CheckSearch" in result.output
        assert "PrepareCalendar" not in result.output  # internal helper, not a real check

    def test_list_checks_output_is_sorted(self) -> None:
        """--list-checks output should be alphabetically sorted"""
        runner = CliRunner()
        result = runner.invoke(check_server_compatibility, ["--list-checks"])
        names = [line.strip() for line in result.output.splitlines() if line.strip()]
        assert names == sorted(names)


class TestCliCalendarOption:
    """Test --caldav-calendar CLI option"""

    def test_caldav_calendar_option_exists(self) -> None:
        """--caldav-calendar should be a valid CLI option"""
        runner = CliRunner()
        result = runner.invoke(check_server_compatibility, ["--help"])
        assert "--caldav-calendar" in result.output


class TestCliRunFeature:
    """Test --run-feature CLI option"""

    def test_run_feature_option_exists(self) -> None:
        """--run-feature should be a valid CLI option"""
        runner = CliRunner()
        result = runner.invoke(check_server_compatibility, ["--help"])
        assert "--run-feature" in result.output


class TestCliNameFallback:
    """Test --name falls back to config file when not found in registry"""

    def test_name_not_in_registry_falls_back_to_config(self) -> None:
        """When --name is given and not found in registry, should try config file"""
        runner = CliRunner()
        mock_registry = MagicMock()
        mock_registry.get.return_value = None  # name not found in registry

        with (
            patch(
                "caldav_server_tester.caldav_server_tester._find_caldav_test_registry",
                return_value=mock_registry,
            ),
            patch(
                "caldav_server_tester.caldav_server_tester.get_davclient",
                return_value=None,
            ) as mock_get,
        ):
            runner.invoke(
                check_server_compatibility,
                ["--name", "myserver"],
            )
            # Should have called get_davclient (config file path), not raised UsageError
            mock_get.assert_called_once()
            call_kwargs = mock_get.call_args
            assert call_kwargs.kwargs.get("name") == "myserver"

    def test_name_in_registry_uses_registry(self) -> None:
        """When --name is given and found in registry, should use registry server"""
        runner = CliRunner()
        mock_server = MagicMock()
        mock_server.get_sync_client.return_value.__enter__ = lambda s: MagicMock()
        mock_server.get_sync_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_registry = MagicMock()
        mock_registry.get.return_value = mock_server

        with (
            patch(
                "caldav_server_tester.caldav_server_tester._find_caldav_test_registry",
                return_value=mock_registry,
            ),
            patch("caldav_server_tester.caldav_server_tester._check_server") as mock_check,
        ):
            runner.invoke(
                check_server_compatibility,
                ["--name", "knownserver"],
            )
            mock_check.assert_called_once()

    def test_caldav_features_forwarded_to_check_server(self) -> None:
        """--caldav-features must reach _check_server on the registry path.

        Previously the flag was silently dropped for --name/registry servers
        (honoured only on the explicit-config path via get_davclient), so a
        write delay (synchronous-write) could not be activated without editing the
        registry server's config.
        """
        runner = CliRunner()
        mock_registry = MagicMock()
        mock_registry.get.return_value = MagicMock()

        with (
            patch(
                "caldav_server_tester.caldav_server_tester._find_caldav_test_registry",
                return_value=mock_registry,
            ),
            patch("caldav_server_tester.caldav_server_tester._check_server") as mock_check,
        ):
            runner.invoke(
                check_server_compatibility,
                ["--name", "knownserver", "--caldav-features", "infomaniak"],
            )
            mock_check.assert_called_once()
            assert mock_check.call_args.kwargs.get("features") == "infomaniak"

    def test_find_registry_works_when_tests_shadowed_in_sys_modules(self) -> None:
        """Registry discovery must succeed even when sys.modules['tests'] points elsewhere.

        When the CLI is installed and run, its own tests/ package ends up in
        sys.modules before _find_caldav_test_registry() runs.  That used to
        shadow the caldav project's tests/test_servers and cause the function
        to return None.
        """
        # Only meaningful if caldav is checked out as source (has tests/test_servers)
        from pathlib import Path

        import caldav

        caldav_root = Path(caldav.__file__).parent.parent
        if not (caldav_root / "tests" / "test_servers" / "__init__.py").exists():
            return  # skip — caldav is not a source checkout

        # Inject a fake conflicting 'tests' module that has no test_servers attr
        fake_tests = types.ModuleType("tests")
        fake_tests.__path__ = ["/some/unrelated/tests"]

        saved_tests = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "tests" or k.startswith("tests.")}
        sys.modules["tests"] = fake_tests
        try:
            registry = _find_caldav_test_registry()
        finally:
            for k in list(sys.modules):
                if k == "tests" or k.startswith("tests."):
                    del sys.modules[k]
            sys.modules.update(saved_tests)

        assert registry is not None, (
            "_find_caldav_test_registry() returned None even though caldav source is available; "
            "the 'tests' shadowing bug was not fixed"
        )

    def test_name_lookup_is_case_insensitive(self) -> None:
        """--name radicale should match a registry entry named 'Radicale'"""
        runner = CliRunner()
        mock_server = MagicMock()
        mock_server.name = "Radicale"

        mock_registry = MagicMock()
        mock_registry.get.return_value = None  # exact match fails
        mock_registry.all_servers.return_value = [mock_server]

        with (
            patch(
                "caldav_server_tester.caldav_server_tester._find_caldav_test_registry",
                return_value=mock_registry,
            ),
            patch("caldav_server_tester.caldav_server_tester._check_server") as mock_check,
        ):
            runner.invoke(
                check_server_compatibility,
                ["--name", "radicale"],
            )
            mock_check.assert_called_once()


class TestRunLifecycle:
    """Finding #3: the run lifecycle must always clean up and emit the report."""

    def _kwargs(self, **overrides) -> dict:
        kwargs = dict(
            conn=Mock(),
            run_checks=(),
            run_features=(),
            verbose=False,
            output_format="text",
            show_diff=False,
            no_cleanup=False,
            calendar=None,
        )
        kwargs.update(overrides)
        return kwargs

    def test_report_emitted_even_when_cleanup_raises(self) -> None:
        """A server answering the calendar DELETE with 500 must not discard the report."""
        mock_obj = Mock()
        mock_obj.cleanup.side_effect = Exception("DELETE returned 500")
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report") as mock_emit,
        ):
            cst._run_lifecycle(**self._kwargs())

        mock_obj.cleanup.assert_called_once()
        mock_emit.assert_called_once()

    def test_cleanup_and_report_run_when_a_check_raises(self) -> None:
        """A check raising mid-run must still trigger cleanup and emit the report."""
        mock_obj = Mock()
        mock_obj.check_all.side_effect = AssertionError("a check blew up")
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report") as mock_emit,
        ):
            with pytest.raises(AssertionError):
                cst._run_lifecycle(**self._kwargs())

        mock_obj.cleanup.assert_called_once()
        mock_emit.assert_called_once()

    def test_ctrl_c_still_cleans_up(self) -> None:
        """An interrupted run must not leave probe values on the user's calendar."""
        mock_obj = Mock()
        mock_obj.check_all.side_effect = KeyboardInterrupt
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report"),
        ):
            with pytest.raises(KeyboardInterrupt):
                cst._run_lifecycle(**self._kwargs())

        mock_obj.cleanup.assert_called_once()

    @pytest.mark.parametrize("signame", ["SIGTERM", "SIGHUP"])
    def test_a_signal_still_cleans_up(self, signame) -> None:
        """Python's default SIGTERM and SIGHUP end the process without running
        finally blocks: a plain `kill`, a closed terminal or a dropped ssh
        session skipped both the cleanup and the probes' own restores of
        calendar properties."""
        import os
        import signal

        signum = getattr(signal, signame)
        mock_obj = Mock()
        mock_obj.check_all.side_effect = lambda: os.kill(os.getpid(), signum)
        before = signal.getsignal(signum)
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report"),
        ):
            with pytest.raises(SystemExit):
                cst._run_lifecycle(**self._kwargs())

        mock_obj.cleanup.assert_called_once()
        assert signal.getsignal(signum) is before

    def test_a_second_signal_does_not_cut_the_cleanup_short(self) -> None:
        import os
        import signal

        mock_obj = Mock()
        mock_obj.check_all.side_effect = lambda: os.kill(os.getpid(), signal.SIGTERM)
        finished = []

        def cleanup(force):
            os.kill(os.getpid(), signal.SIGTERM)
            finished.append(True)

        mock_obj.cleanup.side_effect = cleanup
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report") as mock_emit,
        ):
            with pytest.raises(SystemExit):
                cst._run_lifecycle(**self._kwargs())

        assert finished
        mock_emit.assert_called_once()

    def test_a_handler_python_did_not_install_is_restored_as_the_default(self) -> None:
        """signal.signal() answers None for a handler not set from Python,
        and refuses None when it is handed back."""
        import signal

        calls = []

        def fake_signal(signum, handler):
            if handler is None:
                raise TypeError("signal handler must be signal.SIG_IGN, signal.SIG_DFL, or a callable object")
            calls.append((signum, handler))
            return None

        mock_obj = Mock()
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report"),
            patch.object(cst.signal, "signal", side_effect=fake_signal),
        ):
            cst._run_lifecycle(**self._kwargs())

        assert (signal.SIGTERM, signal.SIG_DFL) in calls

    def test_no_cleanup_skips_cleanup_but_still_reports(self) -> None:
        mock_obj = Mock()
        with (
            patch.object(cst, "ServerQuirkChecker", return_value=mock_obj),
            patch.object(cst, "_emit_report") as mock_emit,
        ):
            cst._run_lifecycle(**self._kwargs(no_cleanup=True))

        mock_obj.cleanup.assert_not_called()
        mock_emit.assert_called_once()


class TestCleanupOnlyReporting:
    """Finding #7: --cleanup-only must not report success when the purge failed."""

    def test_reports_errors_and_fails(self) -> None:
        import click

        mock_obj = Mock()
        mock_obj.cleanup_test_data.return_value = (0, 2)
        with patch.object(cst, "ServerQuirkChecker", return_value=mock_obj):
            with pytest.raises(click.ClickException):
                cst._do_cleanup_only(Mock(), None)

    def test_clean_run_does_not_fail(self) -> None:
        mock_obj = Mock()
        mock_obj.cleanup_test_data.return_value = (3, 0)
        with patch.object(cst, "ServerQuirkChecker", return_value=mock_obj):
            cst._do_cleanup_only(Mock(), None)  # must not raise


class TestExplicitUrlExtraClients:
    """Finding #8: --caldav-url must still honour extra --config-section accounts."""

    def test_extra_config_sections_become_extra_clients(self) -> None:
        runner = CliRunner()
        main_conn = MagicMock()
        extra_conn = MagicMock()

        def fake_get_davclient(**kwargs):
            if kwargs.get("url"):
                return main_conn
            if kwargs.get("config_section"):
                return extra_conn
            return None

        with (
            patch.object(cst, "get_davclient", side_effect=fake_get_davclient),
            patch.object(cst, "_run_lifecycle") as mock_lifecycle,
        ):
            result = runner.invoke(
                check_server_compatibility,
                ["--caldav-url", "https://example.com/dav/", "--config-section", "user2"],
            )

        assert result.exit_code == 0, result.output
        assert mock_lifecycle.call_count == 1
        _, kwargs = mock_lifecycle.call_args
        assert kwargs.get("extra_clients") == [extra_conn]
