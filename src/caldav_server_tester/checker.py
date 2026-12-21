import contextlib
import copy
import inspect
import logging
import re
import time

import caldav
from caldav.compatibility_hints import FeatureSet, write_delay

from . import checks
from .checks_base import Check, ProbedFeatureSet, takes_effect, wait_for_search_index

## Check classes that were merged into another one: the old name, as given to
## --run-checks, runs the new class.  Kept until the next major release.
RENAMED_CHECKS = {"CheckRelatedTo": "PrepareCalendar"}

## HTTP methods that change server state.  A server without synchronous-write settles each of
## these asynchronously, so the checker sleeps after every such request.
WRITE_HTTP_METHODS = frozenset({"PUT", "DELETE", "MKCALENDAR", "MKCOL", "PROPPATCH", "MOVE", "COPY", "POST"})

## cal_id / display-name prefixes for every throwaway calendar this tool creates
## while probing (the main test calendar, the make/delete and display-name
## probes, the free-namespace uniqueness probe and the scheduling probes).  The
## cleanup sweep removes any leftover matching these, so a crashed run, an
## exception, or an asynchronous server-side DELETE cannot make calendars
## accumulate (some servers cap the number of calendars per principal).
PROBE_CALENDAR_PREFIXES = (
    "caldav-server-checker",  # main test calendar + mkdel / display-name probes
    "testcalendar-",  # free-namespace uniqueness probe
    "csc-",  # inbox-delivery / attendee / display-name-relocation probes
    "csc_",  # duplicate-uid and move second calendars, encode-at calendar
)


## The free-namespace probe names its calendars testcalendar-<uuid4>.  Matching
## the bare prefix would also match a human's "testcalendar-2019", so the uuid
## shape is required for that one; the other prefixes are distinctive enough on
## their own that no real calendar is plausibly named for them.
_PROBE_UUID_RE = re.compile(r"^testcalendar-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _matches_probe_shape(candidate: str) -> bool:
    """Whether a cal_id or display name is one this tool creates."""
    if _PROBE_UUID_RE.match(candidate):
        return True
    return any(candidate.startswith(p) for p in PROBE_CALENDAR_PREFIXES if p != "testcalendar-")


def _install_write_delay(client, delay):
    """Make ``client`` sleep ``delay`` seconds after every write request.

    Some servers (Infomaniak/SabreDAV) process writes asynchronously: a PUT,
    DELETE, MKCALENDAR, PROPPATCH, ... returns before the change is queryable,
    so an immediate read-back 404s or returns stale data.  Sleeping after each
    write request lets the change settle.  This is the general, write-side
    counterpart of the search-cache delay (which only delays searches).

    The delay is stored on the client and read dynamically by the wrapper, so a
    later call with a different value (or 0) takes effect without re-wrapping.
    Re-wrapping is guarded by a sentinel on the wrapper itself: ``is True``
    rather than a plain truthiness test, because a Mock client's request()
    auto-creates a (truthy) attribute that a naive guard would mistake for an
    existing wrapper.
    """
    client._write_delay = delay
    original_request = client.request
    if getattr(original_request, "_write_delay_wrapper", False) is True:
        return

    def delayed_request(url, method="GET", *args, **kwargs):
        response = original_request(url, method, *args, **kwargs)
        d = getattr(client, "_write_delay", 0)
        if d and str(method).upper() in WRITE_HTTP_METHODS:
            time.sleep(d)
        return response

    delayed_request._write_delay_wrapper = True
    client.request = delayed_request


def _needs_search_index(searcher, xml) -> bool:
    """Whether the server answers this search from its search index.

    A search-cache delay is a lagging index: on Purelymail a time-range or
    text search found a new object only after ~25 s (the profile allows
    180 s), while a plain listing (``events()``, ``children()``) found it
    at once (probed 2026-10-14).  So a time range, an alarm range, raw XML
    or any property filter counts - is-not-defined and defined filters too,
    which keep only an operator.  So does a todo search with
    ``include_completed=False``: its STATUS filters go into the XML of the
    nested searches, where this cannot see them.
    """
    return bool(
        xml
        or (searcher.todo and searcher.include_completed is False)
        or searcher.start
        or searcher.end
        or searcher.alarm_start
        or searcher.alarm_end
        or searcher._property_filters
        or searcher._property_operator
    )


def _install_write_clock(client):
    """Make ``client`` record when it last sent a write request, on the
    class-level clock the search-cache delay counts from.  Guarded against
    re-wrapping like ``_install_write_delay``."""
    from caldav.search import CalDAVSearcher

    original_request = client.request
    if getattr(original_request, "_write_clock_wrapper", False) is True:
        return

    def clocked_request(url, method="GET", *args, **kwargs):
        try:
            return original_request(url, method, *args, **kwargs)
        finally:
            if str(method).upper() in WRITE_HTTP_METHODS:
                CalDAVSearcher._csc_last_write = time.monotonic()

    clocked_request._write_clock_wrapper = True
    client.request = clocked_request


def _delayed_search(self, *args, **kwargs):
    """CalDAVSearcher.search, sleeping first when the last write is younger
    than the search-cache delay - for the rest of that delay only.  With
    ``filtered-only`` (Purelymail) only a search that needs the server's
    index waits; Bedework 3 lags in plain listings too.  Every search is judged, nested
    ones included (caldav adds filters in the searches it recurses into);
    once a sleep has paid the delay, the next search owes nothing."""
    from caldav.search import CalDAVSearcher

    if CalDAVSearcher._csc_search_delay:
        xml = CalDAVSearcher._csc_search_signature.bind_partial(self, *args, **kwargs).arguments.get("xml")
        if not CalDAVSearcher._csc_filtered_only or _needs_search_index(self, xml):
            wait_for_search_index()
    return CalDAVSearcher._csc_undelayed_search(self, *args, **kwargs)


class ServerQuirkChecker:
    """This class will ...

    * Keep the connection details to the server
    * Keep the state of what checks have run
    * Keep the results of all checks that have run
    * Methods for checking all features or a specific feature
    """

    def __init__(self, client_obj, debug_mode="logging", extra_clients=None):
        self._client_obj = client_obj
        self._extra_clients = list(extra_clients or [])
        self._features_checked = ProbedFeatureSet()
        self._default_calendar = None
        self._checks_run = set()  ## checks that has already been running
        ## Probes read what was configured too, also for a feature caldav lacks
        if isinstance(self._client_obj.features, FeatureSet):
            self._client_obj.features = ProbedFeatureSet(self._client_obj.features)
        self.expected_features = self._client_obj.features
        self.principal = self._client_obj.principal()
        self.extra_principals = []
        for ec in self._extra_clients:
            try:
                self.extra_principals.append(ec.principal())
            except Exception:
                pass  ## Skip clients that fail to authenticate or connect
        self.debug_mode = debug_mode

        ## Handle search-cache delay if configured.
        ##
        ## The caldav library owns the searcher objects, so the delay is a
        ## one-time class-level wrap of CalDAVSearcher.search, which both
        ## Calendar.search() and the checks' own searchers go through.  Its
        ## sleep duration is read from a class attribute that EVERY construction
        ## overwrites — including resetting it to 0 when this server has no
        ## delay configured — so a fast server cannot inherit a previous slow
        ## server's delay within the same process.  The delay counts from the
        ## last write any of this checker's clients sent; before the first
        ## one, from now, as the server may have been written to just before.
        from caldav.search import CalDAVSearcher

        search_cache_config = self._client_obj.features.is_supported("search-cache", return_type=dict)
        delay = search_cache_config.get("delay", 1) if search_cache_config.get("behaviour") == "delay" else 0
        if not hasattr(CalDAVSearcher, "_csc_undelayed_search"):
            CalDAVSearcher._csc_undelayed_search = CalDAVSearcher.search
            CalDAVSearcher._csc_search_signature = inspect.signature(CalDAVSearcher.search)
            CalDAVSearcher.search = _delayed_search

        CalDAVSearcher._csc_search_delay = delay
        CalDAVSearcher._csc_filtered_only = bool(search_cache_config.get("filtered-only"))
        CalDAVSearcher._csc_last_write = time.monotonic()
        if delay:
            for client in (self._client_obj, *self._extra_clients):
                _install_write_clock(client)

        ## Handle the post-write delay of a server without synchronous-write.
        ## Unlike search-cache (which wraps the
        ## library-owned Calendar class), every write goes through the client's
        ## request(), which this checker owns - so wrap that per client, covering
        ## the main connection and any extra (scheduling) accounts on the same
        ## asynchronous server.
        configured = write_delay(self._client_obj.features)
        self.configured_write_delay = configured
        ## The observed value is set by CheckSynchronousWrite, which measures it - and
        ## falls back to reporting this configured value where it cannot.  It is
        ## deliberately not recorded here: an observation belongs to the check
        ## that made it, and recording it up front would make the feature look
        ## already-checked to the machinery that verifies every declared feature
        ## was probed.
        if configured:
            for client in (self._client_obj, *self._extra_clients):
                _install_write_delay(client, configured)

    @property
    def delay_probe_timeout(self):
        """How long a probe measuring the server's own write delay should wait.

        With the configured delay suspended (see without_write_delay) the probe
        sees the server's raw behaviour, so it has to be willing to wait longer
        than whoever wrote the profile decided a client should wait.  A 10s poll
        cannot observe a 16s delay: suspending the delay would turn Infomaniak
        from "delayed creation" into "creation does not work".
        """
        return max(10, 2 * self.configured_write_delay)

    @contextlib.contextmanager
    def record_responses(self, methods):
        """Collect the raw responses to requests using one of ``methods``.

        The library hands a probe the object it made and throws the response
        away, so a probe that has to grade what the server *answered* - rather
        than what it ended up doing - has to catch it on the way past.  Yields
        a list that fills up as the requests go out.

        Wraps the same ``client.request`` the write delay wrapper does, and
        restores whatever was there before, so the two nest in either order.
        Only the main client is recorded: everything that creates a calendar
        goes through ``checker.principal``, which belongs to it.
        """
        client = self._client_obj
        captured = []
        original = client.request
        had_own_request = "request" in getattr(client, "__dict__", {})
        wanted = {m.upper() for m in methods}

        def recording_request(url, method="GET", *args, **kwargs):
            response = original(url, method, *args, **kwargs)
            if str(method).upper() in wanted:
                captured.append(response)
            return response

        client.request = recording_request
        try:
            yield captured
        finally:
            if had_own_request:
                client.request = original
            else:
                client.__dict__.pop("request", None)

    @contextlib.contextmanager
    def without_write_delay(self):
        """Run a block with the configured write delay suspended.

        Every ordinary check wants the delay honoured, so its read-backs see
        settled data.  The probes that exist to *measure* the delay want the
        opposite: with the sleep in place the calendar has always materialised
        by the time the poll runs, the observed delay is 0, and the run reports
        "full" for exactly the features the delay was configured because of.

        Suspension is a value change, not an unwrapping - the wrapper reads the
        delay off the client on every request - so it costs nothing and nests
        harmlessly.  Extra (scheduling) clients live on the same asynchronous
        server and are suspended along with the main one.
        """
        clients = [self._client_obj, *self._extra_clients]
        saved = [getattr(client, "_write_delay", 0) for client in clients]
        try:
            for client in clients:
                client._write_delay = 0
            yield
        finally:
            for client, delay in zip(clients, saved):
                client._write_delay = delay

    def check_all(self):
        classes = [
            obj
            for name, obj in inspect.getmembers(checks, inspect.isclass)
            if obj.__module__ == checks.__name__ and issubclass(obj, Check) and obj is not Check
        ]
        for cl in classes:
            cl(self).run_check(only_once=True)

    def check_one(self, check_name):
        if check_name in RENAMED_CHECKS:
            new_name = RENAMED_CHECKS[check_name]
            logging.warning("Check %s is now part of %s; running that instead", check_name, new_name)
            check_name = new_name
        check = getattr(checks, check_name)(self)
        check.run_check()

    @property
    def features_checked(self):
        return self._features_checked

    ## Probe objects PrepareCalendar deliberately PUT far in the past (year 2000).
    ## Sliding-window servers (e.g. OX) hide these from listings/REPORT, so they
    ## must be removed by direct URL rather than discovered via get_objects().
    HIDDEN_PROBE_UIDS = (checks.OLDDATE_EVENT_UID, checks.OLDDATE_TASK_UID)

    def _purge_csc_objects(self, calendars):
        """Delete every ``csc_*`` object from the given calendars.

        Visible objects are found via ``get_objects()`` listing; the year-2000
        probes that a sliding window hides are additionally deleted by direct
        URL.  Returns a ``(removed, errors)`` tuple: ``removed`` is the number of
        objects deleted, ``errors`` is the number of listing/deletion failures
        (each also logged as a warning).  Callers that report cleanup success to
        the user must not claim success when ``errors`` is non-zero — otherwise a
        server answering e.g. 403 to ``get_objects()`` looks like "nothing to clean".
        Failures of the direct-URL probe load are NOT counted: an absent probe
        (the common case) legitimately fails to load.
        """
        removed = 0
        errors = 0
        seen = set()
        for cal in calendars:
            if cal is None or id(cal) in seen:
                continue
            seen.add(id(cal))
            ## listing-based: catches all visible csc_* objects
            try:
                for obj in cal.get_objects():
                    try:
                        uid = str(obj.icalendar_component.get("UID", ""))
                        if uid.startswith("csc_"):
                            obj.delete()
                            removed += 1
                    except Exception as exc:
                        errors += 1
                        logging.warning("Failed to delete a csc_* object: %s", exc)
            except Exception as exc:
                errors += 1
                logging.warning("Failed to list objects while purging test data: %s", exc)
            ## direct-URL: catches probes hidden from listing by a sliding window.
            ## load() first so we only count (and DELETE) probes that actually
            ## exist - a DELETE to an absent URL succeeds silently on some servers.
            for uid in self.HIDDEN_PROBE_UIDS:
                try:
                    obj = checks.url_object(cal, uid)
                    obj.load()
                    obj.delete()
                    removed += 1
                except Exception:
                    pass
        return removed, errors

    ## The task list PrepareCalendar took from the configuration, if any:
    ## never deleted, only purged of csc_ objects
    configured_task_list = None

    ## The keys of a calendar lookup, as principal.calendar() takes them
    CALENDAR_LOOKUP_KEYS = ("name", "cal_id", "cal_url")

    def configured_task_list_lookup(self):
        """The ``principal.calendar()`` keywords for the task list named under
        ``tasks`` in ``test-calendar.compatibility-tests``; empty when none is."""
        test_cal_info = self.expected_features.is_supported("test-calendar.compatibility-tests", return_type=dict)
        tasks = test_cal_info.get("tasks") if isinstance(test_cal_info, dict) else None
        if not isinstance(tasks, dict):
            return {}
        return {k: v for k, v in tasks.items() if k in self.CALENDAR_LOOKUP_KEYS}

    def cleanup(self, force=True):
        """
        Remove anything added by the PrepareCalendar check.

        force=True (default): always clean up.
        force=False: only clean up if 'test-calendar.compatibility-tests' config has cleanup=True.

        The main calendar is deleted wholesale ONLY when PrepareCalendar created
        it (``calendar_was_created``).  When ``--caldav-calendar`` points the tool
        at a pre-existing user calendar, that calendar is never deleted; only its
        ``csc_*`` fixtures are purged.  The dedicated task/journal sibling
        calendars are ones the tool created, so they are deleted wholesale when
        the server supports it - except a task list taken from the
        configuration (``configured_task_list``), which is only purged.

        Afterwards the search-cache delay is switched off: its wrap of
        CalDAVSearcher.search is class-level and would otherwise delay every
        later search in the process (caldav's own tests run this checker).
        """
        from caldav.search import CalDAVSearcher

        try:
            return self._cleanup(force)
        finally:
            CalDAVSearcher._csc_search_delay = 0

    def _cleanup(self, force):
        if not force:
            test_cal_info = self.expected_features.is_supported("test-calendar.compatibility-tests", return_type=dict)
            if not test_cal_info.get("cleanup", False):
                return

        ## Remove the main PrepareCalendar test calendar and its task/journal
        ## siblings.  CheckMakeDeleteCalendar can create probe calendars without
        ## PrepareCalendar ever running, so this part is guarded but the probe
        ## sweep below always runs.
        if hasattr(self, "calendar"):
            ## takes_effect, not is_supported: a delete graded fragile or
            ## ungraceful is unreliable or rude, not unavailable.  Refusing to
            ## even try is how probe calendars pile up - and a leftover
            ## calendar makes the next run's delete probe measure a re-created
            ## id rather than a fresh one, which is a different question with a
            ## different answer.
            can_delete_calendars = takes_effect(self.features_checked, "create-calendar") and takes_effect(
                self.features_checked, "delete-calendar"
            )
            ## Default to False (the safe choice) when PrepareCalendar didn't record
            ## ownership: never delete a calendar we can't prove we created.
            calendar_was_created = getattr(self, "calendar_was_created", False)

            purge_targets = []

            def delete_or_purge(target):
                """Delete a calendar this tool made, or fall back to purging it.

                Calendar.delete() decides whether to retry from the server
                *profile*, not from what this run observed, so a server just
                measured as fragile can still raise straight out of the call.
                An exception escaping here would skip the probe-calendar sweep
                at the end of cleanup() - the pile-up this whole method exists
                to prevent - so one calendar that will not go costs that
                calendar and nothing more.
                """
                try:
                    target.delete()
                except Exception as e:
                    logging.warning("Could not delete the calendar %s (%s); purging its objects instead", target, e)
                    purge_targets.append(target)

            if can_delete_calendars and calendar_was_created:
                delete_or_purge(self.calendar)
            else:
                purge_targets.append(self.calendar)

            ## tasklist/journallist are separate calendars only when PrepareCalendar
            ## created them itself or the configuration named one; the former
            ## may go wholesale.
            for sibling in (self.tasklist, self.journallist):
                if sibling is self.calendar:
                    continue
                if can_delete_calendars and sibling is not self.configured_task_list:
                    delete_or_purge(sibling)
                else:
                    purge_targets.append(sibling)

            if purge_targets:
                self._purge_csc_objects(purge_targets)

        ## Belt-and-suspenders: sweep any throwaway probe calendars that inline
        ## deletion missed (a crash, an exception, or an asynchronous server-side
        ## DELETE).  This is what stops repeated runs from accumulating calendars.
        self._purge_probe_calendars()

    def _purge_probe_calendars(self):
        """Delete leftover throwaway probe calendars across the main and any
        extra (scheduling) principals.

        Matches a calendar's ``cal_id`` (the last URL segment) or its display
        name against ``PROBE_CALENDAR_PREFIXES``.  The display-name check catches
        a second calendar (duplicate-uid, move) made by name only at a
        server-assigned URL, by an older run or because its fixed cal_id was
        taken.  A listing/delete failure is logged and skipped so one stuck
        calendar can't abort the rest of the sweep.  Returns the number
        of calendars deleted.
        """

        ## Calendars the user pointed us at are never ours to delete, however
        ## much their name looks like a probe.  cleanup() already refuses to
        ## delete them (calendar_was_created); the sweep runs afterwards and
        ## would otherwise undo that guard.
        spared = set()
        if self.configured_task_list is not None:
            spared.add(str(getattr(self.configured_task_list, "url", "")).rstrip("/"))
        if not getattr(self, "calendar_was_created", False):
            for attr in ("calendar", "tasklist", "journallist"):
                cal = getattr(self, attr, None)
                if cal is not None:
                    spared.add(str(getattr(cal, "url", "")).rstrip("/"))

        def _is_probe(cal):
            if str(getattr(cal, "url", "")).rstrip("/") in spared:
                return False
            segment = str(cal.url).rstrip("/").rsplit("/", 1)[-1]
            if _matches_probe_shape(segment):
                return True
            try:
                name = cal.get_display_name() or ""
            except Exception:
                name = ""
            return _matches_probe_shape(str(name))

        removed = 0
        for principal in (self.principal, *self.extra_principals):
            try:
                for cal in principal.calendars():
                    if not _is_probe(cal):
                        continue
                    try:
                        cal.delete()
                        removed += 1
                    except Exception as exc:
                        logging.warning("Could not delete leftover probe calendar %s: %s", cal.url, exc)
            except Exception as exc:
                logging.warning("Could not list calendars for probe-calendar cleanup: %s", exc)
                continue
        return removed

    def cleanup_test_data(self, calendar_name=None):
        """Purge caldav-server-tester fixtures without running any checks.

        Used by the CLI ``--cleanup-only`` flag to remove fixtures that have aged
        out of a sliding window (the near-future fixtures shift forward each
        calendar year, so leftovers from previous years accumulate when the
        ``--no-cleanup`` reuse feature is used).  Locates the test calendar and
        its task/journal siblings by id and display name and deletes every
        ``csc_*`` object found, including the hidden year-2000 probes.

        Returns a ``(removed, errors)`` tuple (see ``_purge_csc_objects``).
        """
        cal_id = checks.TEST_CALENDAR_CAL_ID
        candidates = []

        ## by calendar id (and the dedicated task/journal siblings)
        for cid in (cal_id, f"{cal_id}_tasks", f"{cal_id}_journals"):
            try:
                c = self.principal.calendar(cal_id=cid)
                c.get_display_name()  ## force a request so non-existent calendars raise
                candidates.append(c)
            except Exception:
                pass

        ## the task list the configuration names
        lookup = self.configured_task_list_lookup()
        if lookup:
            try:
                c = self.principal.calendar(**lookup)
                c.get_display_name()
                candidates.append(c)
            except Exception:
                pass

        ## by display name
        wanted_names = {n for n in (calendar_name, "Calendar for checking server feature support") if n}
        try:
            for c in self.principal.calendars():
                try:
                    if c.get_display_name() in wanted_names:
                        candidates.append(c)
                except Exception:
                    pass
        except Exception:
            pass

        return self._purge_csc_objects(candidates)

    def _get_deviating_features(self) -> dict:
        """Return observed features whose resolved value differs from the spec default.

        Both sides are resolved by caldav's ``is_supported(feature, str)``, so a
        server-feature compares its support level against the default in
        FeatureSet.FEATURES (or "full"), while an observation or client-feature
        compares its bool ("True"/"False") against the default for its type.
        """
        all_observed = self._features_checked.dotted_feature_set_list(compact=False)
        defaults = FeatureSet()
        deviating = {}
        for feature, info in all_observed.items():
            observed = self._features_checked.is_supported(feature, str)
            if observed != defaults.is_supported(feature, str):
                deviating[feature] = info
        return deviating

    def _compute_diff(self) -> dict:
        """Compare expected (configured) features against observed features.

        Returns a dict mapping feature name to {"expected": ..., "observed": ...}
        for every feature where the support level differs.  Like caldav's
        FeatureSet.compare(), only server-features are compared - the types in
        FeatureSet._UNCHECKABLE_FEATURE_TYPES (observations, client-features,
        ...) carry no support level and cannot be reliably probed.
        """
        observed = self._features_checked.dotted_feature_set_list(compact=False)
        expected_all = self.expected_features.dotted_feature_set_list(compact=False)
        diff = {}
        all_keys = set(observed) | set(expected_all)
        for key in all_keys:
            if FeatureSet.find_feature(key).get("type", "server-feature") in FeatureSet._UNCHECKABLE_FEATURE_TYPES:
                continue
            obs_support = self._features_checked.is_supported(key, str) if key in observed else "unknown"
            exp_support = self.expected_features.is_supported(key, str)
            if obs_support != exp_support:
                diff[key] = {"expected": exp_support, "observed": obs_support}
        return diff

    def report(self, verbose=False, show_diff=False, return_what=str):
        diff = self._compute_diff() if show_diff else None
        ## compact=True collapses sibling sub-features into their parent and
        ## PERMANENTLY mutates the feature set it runs on (dropping per-child
        ## behaviour notes).  Run it on a throwaway copy so the lossless branches
        ## below (hints, verbose text, _get_deviating_features) and any later
        ## caller still see the full, un-collapsed data.
        features = copy.deepcopy(self._features_checked).dotted_feature_set_list(compact=True)
        ret = {
            "caldav_version": caldav.__version__,
            "ts": time.time(),
            "name": getattr(self._client_obj, "server_name", "(noname)"),
            "url": str(self._client_obj.url),
            "features": features,
        }
        if show_diff:
            ret["diff"] = diff

        if return_what == "json":
            from json import dumps

            return dumps(ret, indent=4)
        elif return_what == "yaml":
            import yaml

            return yaml.dump(ret, default_flow_style=False, allow_unicode=True)
        elif return_what == "hints":
            ## Output as a Python dict literal suitable for pasting into compatibility_hints.py
            ## Use compact=False to include all observed features, even those with full support
            all_features = self._features_checked.dotted_feature_set_list(compact=False)
            lines = ["{"]
            for feature, info in sorted(all_features.items()):
                lines.append(f"    {feature!r}: {info!r},")
            lines.append("}")
            return "\n".join(lines)
        elif return_what == dict:
            return ret
        elif return_what == str:
            lines = [
                f"Server: {ret['name']} ({ret['url']})",
                f"caldav library version: {ret['caldav_version']}",
                "",
                "Feature compatibility (non-verbose: showing only deviations from the standard):"
                if not verbose
                else "Feature compatibility:",
            ]
            display_features = (
                self._get_deviating_features()
                if not verbose
                else self._features_checked.dotted_feature_set_list(compact=False)
            )
            lines.append("")
            for feature, info in sorted(display_features.items()):
                support = info.get("support", "?")
                extras = {k: v for k, v in info.items() if k != "support"}
                extra_str = "  " + "  ".join(f"{k}={v}" for k, v in extras.items()) if extras else ""
                description = FeatureSet.FEATURES.get(feature, {}).get("description", "")

                lines.append(f"## {feature}")
                lines.append(f"Feature support level found: {support}")
                if extras:
                    lines.append("Extra check information:")
                    lines.append(extra_str)
                if description:
                    lines.append(f"Description of the feature: {description}")
                lines.append("")
            if not display_features:
                lines.append("  (no issues detected)" if not verbose else "  (no features checked)")

            if show_diff:
                lines.append("Diff (expected vs observed):" if diff else "Diff: no deviations from expectations")
                for feature, change in sorted(diff.items()):
                    lines.append(f"  {feature}: expected={change['expected']}  observed={change['observed']}")

            return "\n".join(lines)
        else:
            raise NotImplementedError("return types accepted: dict, str, 'json', 'yaml', 'hints'")
